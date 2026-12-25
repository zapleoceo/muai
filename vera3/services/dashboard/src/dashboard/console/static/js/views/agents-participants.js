import { AGENTS, ownFace } from "../portraits.js";
import { actorName } from "../ui.js";

export const identity = ({ agent, session }) => JSON.stringify([agent, session ?? null]);
export const registeredId = reference => JSON.stringify(["registration", reference, null]);
export const profileId = name => JSON.stringify(["profile", name]);
const groupId = name => JSON.stringify(["group", name]);
const serviceId = name => JSON.stringify(["service", name]);
const dispatcherId = identity({agent:"dispatcher"});
export const veraId = identity({agent:"vera"});

const departments = new Map([
  ["Разработка", ["разработка", "группа разработки", "отдел разработки", "development", "engineering"]],
  ["ОТК", ["отк", "отдел технического контроля", "контроль качества", "quality assurance", "qa"]],
]);
const names = new Map([...departments].flatMap(([label, keys]) => keys.map(k => [k, label])));
const routes = new Map(Object.entries({
  "ОТК":["otk"], "Разработка":["office_executor"],
  "Входящие":["triage","triage-batch","legacy-dispatcher","telegram-react-draft","voice-completeness"],
  "Медиа":["media-vision","media_transcribe","voice-session","voice-merge"],
  "Память и поиск":["embedding","graph-clusters","identity","pair-roles","rel-extract","rel-verify","search","search-quick","memory-judge","knowledge-facts"],
  "Сессии":["session-parser","claude-session","claude-merge"],
  "Автоматизация":["studio","agent-loop"],
}).flatMap(([group, keys]) => keys.map(key => [key,group])));
const roles = {
  pm:["Менеджер проекта","Готовит постановку задачи из обращения и собирает контекст."],
  otk:["Проверка результата","Проверяет работу исполнителя перед приёмкой."],
  studio:["Студия","Выполняет задания по настроенным профилям агентов."],
  embedding:["Векторизация · Embedding","Преобразует тексты в векторы для поиска по смыслу."],
  triage:["Разбор входящих","Определяет содержание и важность новых сообщений."],
};
const technical = new Map([
  ["watchdog", ["Сторож", "Следит за сроками и зависшими назначениями исполнителей."]],
  ["office_dashboard", ["Пульт", "Действия, выполненные через интерфейс Пульта."]],
  ["probe", ["Проверка связи", "Probe · служебное подключение. Назначение конкретной проверки уточняется по событию."]],
]);
function department(value) {
  const label = value?.normalize("NFKC").trim();
  return label && (names.get(label.toLocaleLowerCase("ru")) || label);
}
function executorGroup(person) {
  const declared = department(person.department || person.actor?.department);
  if (declared) return declared;
  const agent = person.actor?.agent;
  if (technical.has(agent)) return "Автоматизация";
  const role = person.role || person.actor?.role || agent;
  if (["otk","qa","отк"].includes(role?.toLowerCase())) return "ОТК";
  return "Разработка";
}

export function participants(data, people) {
  const actors = new Map(), aliases = new Map();
  const add = (actor, label) => {
    if (actors.has(actor.id)) return actors.get(actor.id);
    if (label) {
      const parent = groupId(label);
      if (!actors.has(parent)) actors.set(parent, { id:parent, label, kind:"group", symbol:"team",
        detail:"Группа", members:[], children:[], pinned:departments.has(label) });
      actor.parent = parent;
      const group = actors.get(parent);
      group.children.push(actor);
      if (actor.profile) group.members.push(actor.profile);
    }
    actors.set(actor.id, actor);
    return actor;
  };
  add({ id:veraId, label:"Вера", kind:"coordinator", detail:"Координация Офиса", symbol:"vera" });
  const d = data.dispatcher;
  for (const label of departments.keys()) add({id:groupId(label), label, kind:"group",
    symbol:"team", detail:"Группа", members:[], children:[], pinned:true});
  const staff = new Map(), tools = new Map();
  const symbols = {secretary:"jobs", translator:"globe", transcriber:"broker", investigator:"search",
    finance:"wallet", analyst:"gauge", pm:"tasks", developer:"exec", otk:"check"};
  for (const role of data.roles || []) {
    const group = role.id === "developer" ? "Разработка" : role.id === "otk" ? "ОТК" : null;
    const id = group ? groupId(group) : JSON.stringify(["role",role.id]);
    const actor = add({id,kind:"role",label:role.name});
    Object.assign(actor,{role,model:data.roleModels?.[role.id],symbol:symbols[role.id],pinned:true,
      detail:role.id === "secretary" ? "Диспетчер и разбор входящих" : "Должность"});
    staff.set(role.id,id);
    for (const tool of role.tools) tools.set(tool.id, {id,tool});
  }
  add({ id:dispatcherId, label:"Диспетчер", title:d.name, alive:d.alive, kind:"dispatcher",
    detail:"Серверный разбор и доставка поручений", symbol:"jobs", pinned:true, priority:110 });
  for (const service of data.managed || []) {
    const local = !service.project || service.project === "vera";
    if (local && tools.has(service.id === "session-parser" ? "claude-session" : service.id)) continue;
    const key = service.project ? service.project + ":" + service.id : service.id;
    const [label, detail] = local && Object.hasOwn(roles,service.id) ? roles[service.id] : [];
    add({ id:serviceId(key), label:label || service.name, kind:"service", symbol:"broker",
      detail:detail || service.description || "Подключённый сервис", service,
      pinned:service.id === "sniffer" || (local && service.id === "pm"),
      priority:local && service.id === "pm" ? 100 : 0 },
      local ? routes.get(service.id) : service.id === "sniffer" ? null : service.project);
  }
  if (!staff.has("finance") && data.financier && !data.managed?.some(s => s.id === "finance" && (!s.project || s.project === "vera"))) {
    add({id:serviceId("financier"), label:"Финансист", kind:"financier", symbol:"broker", detail:"Разбирает финансовые операции"});
  }
  for (const hub of data.hubs || []) {
    add({id:JSON.stringify(["hub",hub.id]), label:hub.name, kind:"hub", symbol:"team", hub,
      detail:"Подключение к источникам сообщений"}, "Подключения");
  }
  for (const profile of data.profiles || []) {
    add({id:profileId(profile.agent_def_id), kind:"profile", symbol:"exec",
      label:profile.name, profile, detail:profile.policy?.role || profile.zone || "Профиль агента"},
      department(profile.policy?.department) || "Настроенные агенты");
  }
  for (const person of people) {
    if (person.alive !== true) continue;
    const address = person.actor ? identity(person.actor) : null;
    const id = person.registration ? registeredId(person.registration) : address || registeredId(person.reference);
    if (address && address !== dispatcherId && address !== veraId) {
      if (!aliases.has(address)) aliases.set(address, id);
      else if (aliases.get(address) !== id) aliases.set(address, null);
    }
    if (id === dispatcherId || id === veraId) continue;
    const [label, info] = technical.get(person.actor?.agent) || [];
    add({ id, label:label || person.label, alive:person.alive, kind:"actor",
      identity:person.actor && actorName(person.actor),
      detail:info || [person.runtime, person.machine].filter(Boolean).join(" · ") || "Исполнитель",
      symbol:"exec", person }, executorGroup(person));
  }
  function resolve(actor) {
    if (!actor) return null;
    const address = identity(actor);
    const id = actor.reference ? registeredId(actor.reference) : aliases.get(address) ?? address;
    return actors.has(id) ? id : null;
  }
  // A journal entry proves past activity, never current availability.
  const caption = a => a && (technical.get(a.agent)?.[0] || actorName(a));
  const events = (data.activity?.items || []).map(e => ({ ...e, from:resolve(e.source), to:resolve(e.target),
    sourceLabel:caption(e.source), targetLabel:caption(e.target) }));
  const registered = new Map([["dispatcher", dispatcherId]]);
  for (const a of actors.values()) {
    const s = a.service;
    if (s && (!s.project || s.project === "vera")) registered.set(s.id === "session-parser" ? "claude-session" : s.id, a.id);
  }
  const broker = serviceId("office-broker");
  for (const call of data.activity?.broker || []) {
    const match = tools.get(call.agent);
    const from = call.agent === "dispatcher" ? dispatcherId : staff.get(call.role) || match?.id || registered.get(call.agent);
    if (!from) continue;
    add({id:broker, kind:"broker", label:"Брокер", symbol:"broker", detail:"Принимает запросы агентов к моделям."});
    events.push({id:call.id, at:call.at, from, to:broker, kind:"broker",
      title:staff.size ? [match?.tool.name || call.agent, call.reason || "Причина выбора не записана"].join(" · ") : null,
      label:call.success ? "Запрос выполнен" : "Ошибка запроса"});
  }
  events.sort((a,b) => Date.parse(b.at) - Date.parse(a.at));
  return {actors, events};
}

const GROUP_FACE = {"Разработка":"developer", "ОТК":"otk"};
const FACE_OF_KIND = {coordinator:"vera", dispatcher:"dispatcher", financier:"finance"};
/** Чей портрет у участника карты: роль и модель. У служб, подключений и сборных групп лица нет. */
export function faceOf(actor) {
  const {person, role} = actor;
  if (person) return {id:ownFace(person.actor?.agent), model:person.model};
  if (actor.profile) return {id:actor.profile.agent_def_id};
  const id = role ? role.id : FACE_OF_KIND[actor.kind] ?? (actor.kind === "group" ? GROUP_FACE[actor.label] : actor.service?.id);
  return Object.hasOwn(AGENTS, id ?? "") ? {id, model:actor.model} : null;
}

export function orderedNodes(actors) {
  return [...actors.values()].filter(a => a.id !== veraId)
    .sort((a,b) => (b.priority || 0) - (a.priority || 0)
      || Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))
      || a.label.localeCompare(b.label, "ru") || a.id.localeCompare(b.id));
}

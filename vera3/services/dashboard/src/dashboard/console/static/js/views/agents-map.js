/** A map of observed Room events. Membership and connectivity use independent evidence. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { icon, svg } from "../kit.js";
import { actorName } from "../ui.js";

const dispatcherId = JSON.stringify(["dispatcher", null]);
const veraId = JSON.stringify(["vera", null]);
const maxOuterNodes = 6;
const center = { x: 500, y: 300 };
const arrowMarker = "vera-agents-contact-arrow";

const identity = ({ agent, session }) => JSON.stringify([agent, session ?? null]);
const registeredId = reference => JSON.stringify(["registration", reference, null]);
const groupId = name => JSON.stringify(["group", name]);
const serviceId = name => JSON.stringify(["service", name]);
const departmentKey = name => name.normalize("NFKC").trim().toLocaleLowerCase("ru");
const departments = [
  { name: "Разработка", aliases: ["разработка", "группа разработки", "отдел разработки", "development"] },
];
const qaDepartments = new Set(["отк", "отдел технического контроля", "контроль качества", "quality assurance", "qa"]);

function coordinationGroups(profiles) {
  const groups = new Map(departments.map(d => [d.name, []]));
  const aliases = new Map(departments.flatMap(d => d.aliases.map(alias => [alias, d.name])));
  const names = new Map();
  for (const profile of profiles || []) {
    const configured = profile.policy?.department?.trim();
    if (!configured) continue;
    const key = departmentKey(configured);
    if (qaDepartments.has(key)) continue;
    const name = aliases.get(key) || names.get(key) || configured;
    names.set(key, name);
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(profile);
  }
  return [...groups].map(([label, members]) => ({
    id: groupId(label), label, kind: "group", symbol: "team", detail: "Группа", members,
    pinned: departments.some(d => d.name === label),
  }));
}

function participants(data, people) {
  const actors = new Map([[veraId, { id: veraId, label: "Вера", kind: "coordinator",
    detail: "Координация Офиса", symbol: "vera" }]]);
  const aliases = new Map();
  const d = data.dispatcher;
  actors.set(dispatcherId, { id: dispatcherId, label: "Диспетчер", title: d.name, alive: d.alive,
    kind: "dispatcher", detail: "Разбор и доставка поручений", symbol: "jobs", pinned: true });
  for (const group of coordinationGroups(data.profiles)) actors.set(group.id, group);
  for (const service of data.managed || []) {
    const id = serviceId(service.id);
    actors.set(id, { id, label: service.name, kind: "service", symbol: "broker",
      detail: service.description || "Подключённый сервис", service,
      pinned: service.id === "sniffer" || service.id === "otk" });
  }
  for (const person of people) {
    const address = person.actor ? identity(person.actor) : null;
    const id = person.registration ? registeredId(person.registration) : address || registeredId(person.reference);
    if (address && address !== dispatcherId && address !== veraId) {
      if (!aliases.has(address)) aliases.set(address, id);
      else if (aliases.get(address) !== id) aliases.set(address, null);
    }
    if (id === dispatcherId || id === veraId) continue;
    actors.set(id, { id, label: person.label, alive: person.alive, kind: "actor",
      identity: person.actor && actorName(person.actor),
      detail: [person.runtime, person.machine].filter(Boolean).join(" · ") || "Исполнитель", symbol: "exec", person });
  }
  function resolve(actor) {
    if (!actor) return null;
    const address = identity(actor);
    const id = actor.reference ? registeredId(actor.reference) : aliases.get(address) ?? address;
    if (!actors.has(id)) actors.set(id, { id, label: actorName(actor), kind: "actor",
      identity: actor.reference && actor.reference.slice(-8),
      detail: actor.reference ? "Историческая регистрация" : "Участник Room", symbol: "team" });
    return id;
  }
  const events = (data.activity?.items || []).map(e => ({ ...e, from: resolve(e.source), to: resolve(e.target) }));
  return { actors, events };
}

function orderedNodes(actors, events) {
  const latest = new Map();
  for (const e of events) {
    for (const id of [e.from, e.to]) {
      if (id && !latest.has(id)) latest.set(id, latest.size);
    }
  }
  const rank = actor => latest.get(actor.id) ?? Number.MAX_SAFE_INTEGER;
  return [...actors.values()].filter(a => a.id !== veraId)
    .sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)) || rank(a) - rank(b)
      || Number(b.alive === true) - Number(a.alive === true) || a.label.localeCompare(b.label, "ru"));
}

function layout(vera, ordered, events, selected) {
  const visible = ordered.slice(0, maxOuterNodes);
  if (selected && ordered.length > maxOuterNodes) {
    const byId = new Map(ordered.map(a => [a.id, a]));
    const required = new Set([...visible.filter(a => a.pinned).map(a => a.id), selected]);
    for (const {from, to} of events) {
      if (from === selected && to) required.add(to);
      if (to === selected && from) required.add(from);
    }
    const priority = [...required].filter(id => byId.has(id)).slice(0, maxOuterNodes);
    const keep = new Set(priority);
    for (const id of priority) {
      if (!visible.some(a => a.id === id)) visible[visible.findLastIndex(a => !keep.has(a.id))] = byId.get(id);
    }
  }
  return [{ ...vera, ...center }, ...visible.map((actor, i) => {
    const angle = i / visible.length * 2 * Math.PI - Math.PI / 2;
    return { ...actor, x: Math.round(center.x + 354 * Math.cos(angle)), y: Math.round(center.y + 194 * Math.sin(angle)) };
  })];
}

function connections(events, nodes, selected) {
  const byId = new Map(nodes.map(node => [node.id, node]));
  const edges = new Map();
  for (const e of events) {
    const from = byId.get(e.from), to = byId.get(e.to);
    if (!from || !to || from === to) continue;
    const key = JSON.stringify([from.id, to.id]);
    if (!edges.has(key)) edges.set(key, { key, from, to });
  }
  const edgeNodes = [...edges.values()].map(({ key, from, to }) => {
    const dx = to.x - from.x, dy = to.y - from.y;
    const length = Math.hypot(dx, dy);
    const ux = dx / length, uy = dy / length;
    const offset = edges.has(JSON.stringify([to.id, from.id])) ? 28 : 12;
    const x1 = from.x + ux * 80, y1 = from.y + uy * (uy > 0 ? 100 : 49);
    const x2 = to.x - ux * 80, y2 = to.y - uy * (uy < 0 ? 100 : 49);
    const cx = (x1 + x2) / 2 - uy * offset, cy = (y1 + y2) / 2 + ux * offset;
    const focused = selected && (selected === from.id || selected === to.id);
    return svg("path", { "data-key": key, "data-selected": String(Boolean(focused)),
      "data-muted": String(Boolean(selected && !focused)), d: `M${x1} ${y1} Q${cx} ${cy} ${x2} ${y2}`,
      "marker-end": `url(#${arrowMarker})`, "vector-effect": "non-scaling-stroke" });
  });
  return svg("svg", { class: "am-lines", viewBox: "0 0 1000 600", preserveAspectRatio: "none", "aria-hidden": "true" },
    svg("defs", {}, svg("marker", { id: arrowMarker, viewBox: "0 0 16 16", refX: 13, refY: 8,
      markerWidth: 22, markerHeight: 22, markerUnits: "userSpaceOnUse", orient: "auto" },
    svg("path", { d: "M3 3 L13 8 L3 13", fill: "none", stroke: "var(--am-link)", "stroke-width": "2.2",
      "stroke-linecap": "round", "stroke-linejoin": "round" }))), ...edgeNodes);
}

function nodeButton(actor, selected, choose) {
  const node = h("button", { class: "am-node", type: "button", "data-key": actor.id, "data-node": actor.id,
    "data-live": String(actor.alive), "data-kind": actor.kind,
    "data-primary": (actor.pinned || actor.id === veraId) ? "true" : null,
    "aria-label": actor.label, "aria-pressed": String(actor.id === selected),
    title: [actor.title || actor.label, actor.detail, actor.alive === true ? "На связи" : actor.alive === false ? "Вне сети" : ""]
      .filter(Boolean).join(" · "),
    onclick: () => choose(actor.id) },
  h("span", { class: "am-node-icon" }, icon(actor.symbol, 18)), h("span", { class: "am-node-label" }, actor.label));
  node.style.setProperty("--map-x", actor.x / 10 + "%");
  node.style.setProperty("--map-y", actor.y / 6 + "%");
  return node;
}

function journal(events, actors, selected, data, open) {
  const items = selected ? events.filter(e => e.from === selected || e.to === selected) : events;
  if (!items.length) {
    return h("p", { class: "am-empty muted" }, data.activity === null ? "Журнал взаимодействий недоступен."
      : selected ? "За последние 6 часов для этого узла нет подтверждённых событий." : "Пока нет подтверждённых событий.");
  }
  return h("ol", { class: "am-history bare", "aria-label": "События взаимодействия" },
    ...items.map(e => {
      const source = actors.get(e.from);
      const target = actors.get(e.to);
      const content = [h("span", { class: "am-event-main" },
        h("strong", {}, e.label), h("time", { dateTime: e.at }, when(e.at))),
      h("small", { class: "am-direction" }, source?.label, target && icon("next", 12), target?.label),
      e.title && h("small", { class: "am-event-task" }, e.title)];
      return h("li", { "data-key": e.id }, e.room && e.task_id
        ? h("button", { type: "button", class: "am-event", onclick: () => open("task", { room: e.room, taskId: e.task_id }) },
            ...content, icon("external", 13))
        : h("div", { class: "am-event" }, ...content));
    }));
}

export function agentMap(data, people, selected, choose, open, passport) {
  const { actors, events } = participants(data, people);
  selected = actors.has(selected) ? selected : null;
  const ordered = orderedNodes(actors, events);
  const nodes = layout(actors.get(veraId), ordered, events, selected);
  const current = actors.get(selected);
  const known = [...actors.values()].sort((a, b) => a.label.localeCompare(b.label, "ru") || a.id.localeCompare(b.id));
  const labels = new Map();
  for (const a of known) labels.set(a.label, (labels.get(a.label) ?? 0) + 1);
  const filter = h("select", { "aria-label": "Участник карты", "data-value": selected ?? "",
    onchange: e => choose(e.target.value || null) }, h("option", { value: "" }, "Все участники"),
  ...known.map(a => h("option", { value: a.id },
    labels.get(a.label) > 1 ? [a.label, a.identity || a.detail].join(" · ") : a.label)));
  filter.value = selected ?? "";
  return h("section", { class: "am-shell", "aria-label": "Карта связей", "data-key": "agent-map" },
    h("div", { class: "am-graphic" },
      h("header", { class: "am-header" }, h("h2", {}, "Карта связей"), filter),
      h("div", { class: "am-stage" }, connections(events, nodes, selected), ...nodes.map(a => nodeButton(a, selected, choose))),
      h("div", { class: "am-legend" }, h("small", {}, "Стрелка — связь по событию"), ordered.length > maxOuterNodes
        ? h("small", {}, `На карте ${nodes.length} из ${actors.size}`) : null)),
    h("div", { class: "am-panel" },
      current && h("section", { class: "am-selection", "aria-label": "Выбранный участник", "data-key": current.id },
        h("p", {}, h("strong", {}, current.label)), h("small", {}, current.detail), passport(current)),
      h("header", { class: "am-header" }, h("h2", {}, "Активность"),
        data.activity?.generated_at && h("small", {}, when(data.activity.generated_at))),
      journal(events, actors, selected, data, open)));
}

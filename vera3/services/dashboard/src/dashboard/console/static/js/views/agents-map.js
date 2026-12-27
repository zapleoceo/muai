/** A map of observed Room events. Membership and connectivity use independent evidence. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { icon, svg } from "../kit.js";
import { avatar } from "../portraits.js";
import { faceOf, identity, orderedNodes, participants, registeredId, veraId } from "./agents-participants.js";
import { accountGeometry, accountMap } from "./agent-accounts.js";

function layout(stage) {
  const nodes = [...stage.querySelectorAll(".am-node")];
  if (stage.dataset.development==="true") return accountGeometry(stage,nodes);
  const width = stage.clientWidth;
  const n = nodes.length - 1;
  const focusRadius = nodes[0].dataset.kind === "coordinator" ? 28 : 24;
  // Split overflow evenly above and below the central ring. Keep room for two-line captions.
  const extra = Math.max(0, n - 8);
  const pairs = Math.ceil(extra / (2 * Math.max(2, Math.floor(width / 100))));
  const columns = pairs ? Math.ceil(extra / (2 * pairs)) : 0;
  const intervals = 2 + 2 * pairs;
  const available = stage.parentElement.clientHeight;
  // When scrolling is necessary, fit complete rows around the focused node.
  const visible = Math.max(1, Math.floor((available - 116) / 172)) * 2;
  const step = visible < intervals ? available / (visible + 1) : (available - 116) / intervals;
  const gap = Math.max(86, Math.min(150, Math.floor(step)));
  // In a short viewport open on the central ring, with all additional rows reachable below.
  const stacked = visible < intervals && extra > 0;
  const origin = stacked ? Math.max(gap + 32, gap * 1.5 - 10) : intervals * gap / 2 + 58;
  const height = stacked ? origin + (intervals - 1) * gap + 60 : 2 * origin;
  stage.style.setProperty("--am-origin", origin + "px");
  stage.style.setProperty("--am-ring", 2 * gap + "px");
  stage.style.height = height + "px";
  const points = new Map();
  const outer = Math.min(n, 8);
  nodes.forEach((node, index) => {
    let x = .5, y = 0;
    if (index && index <= outer) {
      // Keep three independent label lanes even in a 280px wide window.
      const right = Math.ceil((outer - 2) / 2);
      if (index === 1) y = -1;
      else if (index === outer) y = 1;
      else {
        const east = index <= right + 1;
        const count = east ? right : outer - right - 2;
        y = (east ? index - 2 : outer - index - 1) - (count - 1) / 2;
        x += (east ? 1 : -1) * (.325 - .032 * Math.abs(y));
      }
    } else if (index > outer) {
      const slot = index - outer - 1;
      const band = Math.floor(slot / columns);
      const count = Math.min(columns, n - outer - band * columns);
      x = (slot % columns + .5) / count;
      y = stacked ? band + 2 : (band % 2 ? -1 : 1) * (2 + Math.floor(band / 2));
    }
    node.style.setProperty("--map-x", 100 * x + "%");
    node.style.setProperty("--map-y", (100 * (origin + y * gap) / height) + "%");
    node.style.width = Math.min(128, width / (index > outer ? columns : 3.6) - 4) + "px";
    points.set(node.dataset.node, { x:x * width, y:origin + y * gap, r:index ? 20 : focusRadius });
  });
  return points;
}

function curve(a, b) {
  const dx = b.x - a.x, dy = b.y - a.y;
  const length = Math.hypot(dx, dy);
  // A stronger bend keeps near-vertical handoffs clear of the sender's caption.
  const bend = Math.abs(dx) < 48 ? Math.min(108, Math.max(64, length * .62)) : Math.min(88, length * .23);
  const cx = (a.x + b.x) / 2 - dy * bend / length;
  const cy = (a.y + b.y) / 2 + dx * bend / length;
  const end = p => {
    const angle = Math.atan2(cy - p.y, cx - p.x);
    const r = p.r + (Math.sin(angle) > .72 ? 35 : 4);
    return [p.x + r * Math.cos(angle), p.y + r * Math.sin(angle)];
  };
  return `M${end(a)} Q${cx},${cy} ${end(b)}`;
}

// The same custom element survives live DOM patches. Only an arriving event can start a pulse.
class AgentOrbit extends HTMLElement {
  static observedAttributes = ["data-update"];
  connectedCallback() {
    this.parentElement.onscroll = () => { this.offset = this.parentElement.scrollTop; };
    this.observer = new ResizeObserver(() => this.paint());
    this.observer.observe(this.parentElement);
    this.refresh();
  }
  disconnectedCallback() { this.observer?.disconnect(); }
  attributeChangedCallback() { if (this.isConnected) queueMicrotask(() => this.refresh()); }
  refresh() {
    if (!this.isConnected) return;
    const ids = JSON.parse(this.dataset.events);
    const fresh = new Set();
    if (ids && this.seen) {
      for (const id of ids) {
        if (this.seen.has(id)) break;
        fresh.add(id);
      }
    }
    if (ids?.length || !this.seen) this.seen = ids && new Set(ids);
    const focus = this.querySelector('[aria-pressed=true]')?.dataset.node;
    if (this.focusId !== focus) {
      this.focusId = focus;
      this.closest(".am-shell").querySelector(".am-panel").scrollTop = 0;
      this.offset = null;
    }
    this.paint(fresh);
  }
  paint(fresh) {
    if (!this.clientWidth || !this.isConnected) return;
    // Patching removes inline geometry before layout, temporarily collapsing the viewport.
    const scroller = this.parentElement;
    const points = layout(this);
    const target = points.get(this.focusId) || points.get(this.dataset.scope);
    if (this.scope !== this.dataset.scope || this.offset == null || this.width !== this.clientWidth ||
        this.viewport !== scroller.clientHeight || this.extent !== this.clientHeight) {
      this.extent = this.clientHeight;
      this.scope = this.dataset.scope;
      this.width = this.clientWidth;
      this.viewport = scroller.clientHeight;
      this.offset = this.dataset.staff === "true" && !this.focusId ? 0 : target.y + 12 - scroller.clientHeight / 2;
    }
    scroller.scrollTop = this.offset;
    this.offset = scroller.scrollTop;
    for (const path of this.querySelectorAll(".am-lines > path")) {
      const [from, to] = JSON.parse(path.dataset.key);
      const d = curve(points.get(from), points.get(to));
      path.setAttribute("d", d);
      if (!fresh?.has(path.dataset.event) || document.hidden ||
          matchMedia("(prefers-reduced-motion: reduce)").matches) continue;
      const motion = svg("animateMotion", { path:d, dur:"1.65s", begin:"indefinite" });
      const light = svg("circle", { class:"am-light", r:4 }, motion);
      path.ownerSVGElement.append(light);
      motion.addEventListener("endEvent", () => light.remove(), {once:true});
      motion.beginElement();
    }
  }
}
if (!customElements.get("vera-agent-orbit")) customElements.define("vera-agent-orbit", AgentOrbit);

let update = 0;
function connections(events, nodes, selected, group) {
  const edges = new Map();
  const ids = new Set(nodes.map(node => node.id));
  for (const e of events) {
    if (!ids.has(e.from) || !ids.has(e.to) || e.from === e.to) continue;
    const key = JSON.stringify([e.from, e.to]);
    if (!edges.has(key)) edges.set(key, e);
  }
  const paths = [...edges].map(([key, e]) => {
    const focused = selected && (selected === group?.id || selected === e.from || selected === e.to);
    return svg("path", { "data-key":key, "data-event":e.id, "data-selected":String(Boolean(focused)),
      "data-muted":String(Boolean(selected && !focused)), "marker-end":"url(#am-arrow)" });
  });
  return svg("svg", { class:"am-lines", "aria-hidden":"true" },
    svg("defs", {}, svg("marker", { id:"am-arrow", viewBox:"0 0 10 10", refX:9, refY:5,
      markerWidth:10, markerHeight:10, markerUnits:"userSpaceOnUse", orient:"auto" },
    svg("path", { d:"M0 0 L10 5 L0 10 L2.5 5 Z", fill:"var(--am-link)" }))), ...paths);
}

function nodeButton(actor, selected, choose, centerId) {
  const center = actor.id === centerId;
  const team = actor.kind === "group" && (actor.label === "ОТК" || actor.label === "Разработка");
  const face = faceOf(actor);
  const size = team ? actor.children.filter(a => a.person?.alive === true).length : actor.children?.length;
  return h("button", { class:"am-node", type:"button", "data-key":actor.id, "data-node":actor.id,
    "data-live":String(actor.alive), "data-kind":actor.kind, "data-role":actor.role?.id, "data-center":String(center),
    "data-primary":(actor.pinned || center) ? "true" : null,
    "aria-label":actor.label, "aria-pressed":String(actor.id === selected),
    title:[actor.title || actor.label, actor.detail, team && `На связи: ${size}`,
      actor.alive === true ? "На связи" : actor.alive === false ? "Не на связи" : ""]
      .filter(Boolean).join(" · "),
    onclick:() => choose(actor.id) },
  h("span", { class:"am-node-icon" }, face ? avatar(face.id, face.model) : icon(actor.symbol || "team", center ? 25 : 19),
    size != null && h("small", { class:"am-size" }, String(size))),
  h("span", { class:"am-node-label" }, actor.label),
  actor.person?.currentTask && h("small", {class:"am-work-brief"}, actor.person.currentTask.label));
}

function journal(items, actors, selected, data, open) {
  if (!items.length) {
    return h("p", { class:"am-empty muted" }, data.activity === null ? "Журнал взаимодействий недоступен."
      : data.activity === undefined ? "Загружаем журнал взаимодействий…"
      : selected ? "За последние 6 часов для этого узла нет подтверждённых событий." : "Пока нет подтверждённых событий.");
  }
  return h("ol", { class:"am-history bare", "aria-label":"События взаимодействия" },
    ...items.map(e => {
      const source = actors.get(e.from)?.label || e.sourceLabel;
      const target = actors.get(e.to)?.label || e.targetLabel;
      const content = [h("span", { class:"am-event-main" },
        h("strong", {}, e.label), h("time", { dateTime:e.at }, when(e.at))),
      h("small", { class:"am-direction" }, source, target && h("span", {class:"am-to"}, "→"), target),
      e.title && h("small", { class:"am-event-task" }, e.title)];
      return h("li", { "data-key":e.id }, e.room && e.task_id
        ? h("button", { type:"button", class:"am-event", onclick:() => open("task", { room:e.room, taskId:e.task_id }) },
            ...content, icon("external", 13))
        : h("div", { class:"am-event" }, ...content));
    }));
}

export function agentMap(data, people, selected, choose, open, passport, controls, directory, compact=false) {
  const { actors, events } = participants(data, people);
  // An agent without a node opens in the panel. The graph itself stays unfocused.
  const outside = selected && !actors.has(selected) ? directory?.find(selected) : null;
  selected = actors.has(selected) ? selected : null;
  const current = outside || actors.get(selected);
  const group = current?.kind === "group" ? current : actors.get(current?.parent);
  const center = group || actors.get(veraId);
  const project = id => group ? id : actors.get(id)?.parent || id;
  const routes = events.map(e => ({ ...e, from:project(e.from), to:project(e.to) }));
  const visible = group ? group.children || [] : [...actors.values()].filter(a => !a.parent);
  const ordered = orderedNodes(new Map(visible.map(a => [a.id, a])), routes);
  const nodes = [center, ...ordered.filter(a => a.id !== center.id)];
  const development = group?.label === "Разработка" && ordered.some(a=>a.person);
  const make = a=>nodeButton(a,selected,choose,center.id);
  const match = id => selected === id || actors.get(id)?.parent === selected;
  const same = a => a && (a.reference ? registeredId(a.reference) : identity(a)) === outside.id;
  const items = outside ? events.filter(e => same(e.source) || same(e.target))
    : selected ? events.filter(e => match(e.from) || match(e.to)) : events;
  const known = [...actors.values()].sort((a, b) => a.label.localeCompare(b.label, "ru") || a.id.localeCompare(b.id));
  const labels = new Map();
  for (const a of known) labels.set(a.label, (labels.get(a.label) ?? 0) + 1);
  const filter = h("select", { "aria-label":compact?"Выбрать агента":"Участник карты", "data-value":current?.id ?? "",
    onchange:e => choose(e.target.value || null) }, h("option", { value:"" }, "Все участники"),
  ...known.map(a => h("option", { value:a.id },
    labels.get(a.label) > 1 ? [a.label, a.identity || a.detail].join(" · ") : a.label)),
  outside && h("option", { value:outside.id }, outside.label + " · " + outside.stateName));
  filter.value = current?.id ?? "";
  return h("section", { class:"am-shell am-orbit"+(compact?" am-compact":""), "aria-label":compact?"Агенты и настройки":"Карта связей", "data-key":"agent-map" },
    h("div", { class:"am-graphic" },
      h("header", { class:"am-header" }, group
        ? h("button", { type:"button", class:"am-back", onclick:() => choose(null) }, "← Назад")
        : h("h2", {}, compact?"Агенты и настройки":"Карта связей"), filter),
      h("div", { class:"am-scroll" },
        compact ? h("div",{class:"am-stage am-roster","data-development":String(development)},
          ...(development ? accountMap(nodes,make) : nodes.map(make))) : h("vera-agent-orbit", { class:"am-stage", "data-staff":String(!!data.roles?.length && !group),
          "data-development":String(development),
          "data-scope":center.id, "data-update":++update,
          "data-events":JSON.stringify(data.activity ? events.map(e => e.id) : null) },
          connections(routes, nodes, selected, group), ...(development ? accountMap(nodes,make) : nodes.map(make)))),
      !compact && h("div", { class:"am-legend" }, h("small", {}, "Стрелки показывают передачи"),
        h("small", {}, group ? `Узлов в группе: ${ordered.length}` : `Узлов: ${nodes.length}`))),
    h("div", { class:"am-panel", "data-focus":outside ? "record" : current?.kind },
      !current && directory?.view(),
      current && h("section", { class:"am-selection", "data-kind":current.kind, "aria-label":"Выбранный участник", "data-key":current.id },
        outside ? h("button", { class:"am-return am-return-search", type:"button", onclick:directory.back }, "К поиску")
          : current.kind !== "group" && h("button", { class:"am-return", type:"button",
            onclick:() => choose(current.parent || null) }, compact?"К списку":"К карте"),
        ...(outside || current.kind === "coordinator" || current.role || current.person ? [] : [
          h("p", {}, h("strong", {}, current.label)), h("small", {}, current.detail)]),
        passport(current, actors, items)),
      controls?.(current, actors),
      h("header", { class:"am-header" }, h("h2", {}, "Активность"),
        data.activity?.generated_at && h("small", {}, when(data.activity.generated_at))),
      journal(items, actors, current, data, open)));
}

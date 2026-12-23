import { box, button, h, sub, svg, tool } from "../kit.js";
import { layoutFamilyGraph } from "./family-graph-layout.js";

const STEP = 1.3;
const MAX_ZOOM = 2;
const READABLE_ZOOM = .75;
const MARGIN = 18;
const edgeType = kind => ({ spouse: "spouse", sibling: "sibling", partner: "partner", parent: "parent" })[kind] || "other";
const edgeLabels = {
  parent: "Родитель → ребёнок",
  spouse: "Супруги",
  partner: "Партнёры",
  sibling: "Брат / сестра",
  other: "Другая связь",
};
const genderLabels = { male: "Мужской", female: "Женский", unknown: "Пол не указан" };
const genderOf = person => ["male", "female"].includes(person.gender) ? person.gender : "unknown";
const details = person => [person.birth, person.death].filter(Boolean).join(" — ") || person.place;

export function createFamilyGraph({ people, relations, selectedId, onPick, overview = false, portrait }) {
  const layout = layoutFamilyGraph(people, relations);
  const lookup = new Map(people.map(person => [person.id, person]));
  const uncertain = new Set(relations.filter(relation =>
    /гипотеза|требует сверки/i.test(relation.confidence || "")).map(relation => relation.id));
  const nodes = new Map();
  const lines = [];
  const viewport = h("div", {
    class: "ft-graph-viewport", role: "region", "aria-label": "Схема семейного дерева", tabIndex: 0,
  });
  const world = box("ft-graph-world");
  Object.assign(world.style, { width: layout.width + "px", height: layout.height + "px" });
  const wires = svg("svg", {
    width: layout.width, height: layout.height, class: "ft-graph-wires", "aria-hidden": "true",
  });
  world.append(wires);
  viewport.append(world);
  const legend = new Set();
  let allLinks = !overview;
  for (const edge of layout.edges) {
    const kind = edgeType(edge.kind);
    const line = svg("polyline", {
      class: "ft-edge ft-edge-" + kind + (uncertain.has(edge.id) ? " ft-edge-uncertain" : ""),
      points: edge.points.map(({ x, y }) => x + "," + y).join(" "),
    });
    lines.push({ line, edge });
    legend.add(kind);
    wires.append(line);
  }
  for (const hub of layout.hubs) {
    const dot = svg("circle", { class: "ft-union-dot", cx: hub.x, cy: hub.y, r: 6 });
    wires.append(dot);
  }
  for (const bounds of layout.nodes) {
    const person = lookup.get(bounds.id);
    const secondary = details(person);
    const gender = genderOf(person);
    const button = h("button", {
      type: "button", class: "ft-graph-node ft-gender-" + gender, title: person.name, "aria-label": person.name, "aria-description": genderLabels[gender],
      onclick: () => onPick(person.id),
      onfocus: () => reveal(bounds),
    }, overview && portrait?.(person), h("strong", {}, person.name), h("span", { class: "ft-node-gender" }, genderLabels[gender]),
    secondary && sub(secondary));
    Object.assign(button.style, {
      left: bounds.x + "px", top: bounds.y + "px",
      width: bounds.width + "px", height: bounds.height + "px",
    });
    nodes.set(person.id, { button, bounds });
    world.append(button);
  }

  const zoomOut = tool("Отдалить", "min", () => zoom(scale / STEP));
  const zoomIn = tool("Приблизить", "plus", () => zoom(scale * STEP));
  const zoomLabel = h("output", { class: "ft-graph-scale", "aria-label": "Масштаб" });
  const toggleLinks = button("Все типы связей", () => {
    allLinks = !allLinks;
    toggleLinks.setAttribute("aria-pressed", String(allLinks));
    updateLinks();
  }, "plain");
  toggleLinks.setAttribute("aria-pressed", String(allLinks));
  const toolbar = box("ft-graph-bar", box("ft-graph-legend",
    ...Object.entries(edgeLabels).filter(([key]) => legend.has(key)).map(([key, label]) =>
      h("span", {}, h("i", { class: "ft-edge-" + key, "aria-hidden": "true" }), label)),
    layout.hubs.length ? h("span", {}, h("b", { class: "ft-union-key", "aria-hidden": "true" }), "Узел пары") : null,
    ...Object.entries(genderLabels).map(([key, label]) =>
      h("span", {}, h("b", { class: "ft-gender-key ft-gender-" + key, "aria-hidden": "true" }), label))),
  box("ft-graph-tools", overview && toggleLinks, zoomOut, zoomLabel, zoomIn, tool("Показать всё", "max", fit)));
  const element = box("ft-graph", toolbar, viewport);
  const pointers = new Map();
  const handler = new AbortController();
  let scale = 1, x = 0, y = 0, width = 0, height = 0, fitted = true, dragged = false;
  let currentId;
  const clamp = (n, min, max) => Math.min(max, Math.max(min, n));
  const listen = (name, fn, options = {}) => viewport.addEventListener(name, fn, {
    ...options, signal: handler.signal,
  });

  function fitScale() {
    return Math.max(.01, Math.min(
      (width - 2 * MARGIN) / (layout.width || 1), (height - 2 * MARGIN) / (layout.height || 1), 1,
    ));
  }

  function draw() {
    const keepVisible = (offset, space, span) => span <= space - 2 * MARGIN
      ? (space - span) / 2
      : clamp(offset, space - span - MARGIN, MARGIN);
    x = keepVisible(x, width, layout.width * scale);
    y = keepVisible(y, height, layout.height * scale);
    world.style.transform = `translate(${x}px, ${y}px) scale(${scale})`;
    zoomLabel.value = Math.round(scale * 100) + "%";
    zoomOut.disabled = scale <= Math.min(.25, fitScale());
    zoomIn.disabled = scale >= MAX_ZOOM;
  }

  function fit() {
    if (!width || !height) return;
    fitted = true;
    scale = fitScale();
    x = (width - layout.width * scale) / 2;
    y = (height - layout.height * scale) / 2;
    draw();
  }

  function transform(next, anchorX, anchorY, targetX = anchorX, targetY = anchorY) {
    const targetScale = clamp(next, Math.min(.25, fitScale()), MAX_ZOOM);
    x = targetX - (anchorX - x) * targetScale / scale;
    y = targetY - (anchorY - y) * targetScale / scale;
    scale = targetScale;
    fitted = false;
    draw();
  }

  function zoom(next, centerX = width / 2, centerY = height / 2) {
    transform(next, centerX, centerY);
  }

  function reveal(bounds) {
    if (!width || !height) return;
    const left = x + bounds.x * scale, top = y + bounds.y * scale;
    const right = left + bounds.width * scale, bottom = top + bounds.height * scale;
    if (left >= 0 && right <= width && top >= 0 && bottom <= height) return;
    center(bounds);
  }

  function center(bounds) {
    x = width / 2 - (bounds.x + bounds.width / 2) * scale;
    y = height / 2 - (bounds.y + bounds.height / 2) * scale;
    fitted = false;
    draw();
  }

  function updateLinks() {
    for (const { line, edge } of lines) {
      const selected = edge.from === currentId || edge.to === currentId || edge.members?.includes(currentId);
      const primary = ["parent", "spouse", "partner"].includes(edge.kind);
      line.classList.toggle("ft-edge-selected", Boolean(selected));
      line.classList.toggle("ft-edge-muted", overview && !selected);
      line.classList.toggle("ft-edge-filtered", !allLinks && !primary && !selected);
    }
  }

  function select(id, { reveal: show = false } = {}) {
    const selected = nodes.get(id);
    if (id !== currentId) {
      nodes.get(currentId)?.button.setAttribute("aria-pressed", "false");
      selected?.button.setAttribute("aria-pressed", "true");
      currentId = id;
      updateLinks();
    }
    if (show && selected) reveal(selected.bounds);
  }

  const resize = new ResizeObserver(() => {
    const nextWidth = viewport.clientWidth, nextHeight = viewport.clientHeight;
    if (!nextWidth || !nextHeight || (nextWidth === width && nextHeight === height)) return;
    const initialSize = !width;
    x += (nextWidth - width) / 2;
    y += (nextHeight - height) / 2;
    width = nextWidth;
    height = nextHeight;
    const active = nodes.get(currentId);
    if (!overview && initialSize && active && fitScale() < READABLE_ZOOM) {
      scale = READABLE_ZOOM;
      center(active.bounds);
      return;
    }
    if (fitted) fit();
    else draw();
  });
  resize.observe(viewport);
  for (const { button } of nodes.values()) button.setAttribute("aria-pressed", "false");
  select(selectedId);

  function position(event) {
    const rect = viewport.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  }
  const separation = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

  listen("pointerdown", event => {
    if (event.button !== 0 || pointers.size > 1) return;
    if (!pointers.size) dragged = false;
    pointers.set(event.pointerId, position(event));
  });
  listen("pointermove", event => {
    const previous = pointers.get(event.pointerId);
    if (!previous) return;
    const point = position(event);
    const other = [...pointers.entries()].find(([id]) => id !== event.pointerId)?.[1];
    if (!dragged && !other && separation(point, previous) < 5) return;
    if (!viewport.hasPointerCapture(event.pointerId)) viewport.setPointerCapture(event.pointerId);
    viewport.classList.add("ft-graph-dragging");
    pointers.set(event.pointerId, point);
    dragged = true;
    if (other) {
      const ratio = separation(point, other) / Math.max(1, separation(previous, other));
      transform(scale * ratio, (previous.x + other.x) / 2, (previous.y + other.y) / 2,
        (point.x + other.x) / 2, (point.y + other.y) / 2);
    } else {
      x += point.x - previous.x;
      y += point.y - previous.y;
      fitted = false;
      draw();
    }
  });
  function end(event) {
    pointers.delete(event.pointerId);
    if (!pointers.size) viewport.classList.remove("ft-graph-dragging");
  }
  listen("pointerup", end);
  listen("pointercancel", end);
  listen("pointerleave", event => {
    if (!viewport.hasPointerCapture(event.pointerId)) end(event);
  });
  listen("click", event => {
    if (dragged && event.detail) event.stopPropagation();
  }, { capture: true });
  listen("wheel", event => {
    if (!event.ctrlKey && !event.metaKey) return;
    event.preventDefault();
    const point = position(event);
    zoom(scale * Math.exp(-clamp(event.deltaY, -180, 180) * .008), point.x, point.y);
  }, { passive: false });
  listen("keydown", event => {
    if (event.target !== viewport) return;
    const pans = { ArrowLeft: [40, 0], ArrowRight: [-40, 0], ArrowUp: [0, 40], ArrowDown: [0, -40] };
    if (event.key === "+" || event.key === "=") zoom(scale * STEP);
    else if (event.key === "-") zoom(scale / STEP);
    else if (event.key === "0") fit();
    else if (pans[event.key]) {
      const [dx, dy] = pans[event.key];
      x += dx;
      y += dy;
      fitted = false;
      draw();
    } else return;
    event.preventDefault();
  });

  return { element, select, fit, dispose: () => { resize.disconnect(); handler.abort(); } };
}

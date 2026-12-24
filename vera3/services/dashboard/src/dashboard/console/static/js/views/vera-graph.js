import { box, h, tool } from "../kit.js";
import { networkLayout } from "./vera-network-layout.js";

const MIN_ZOOM = .7, MAX_ZOOM = 9, STEP = 1.3;
const clamp = (n, low, high) => Math.max(low, Math.min(high, n));
const initials = name => name.trim().split(/\s+/).slice(0, 2).map(word => Array.from(word)[0]).join("").toUpperCase();
const keys = { ArrowLeft: [1, 0], ArrowRight: [-1, 0], ArrowUp: [0, 1], ArrowDown: [0, -1] };
export const typeNames = { person: "Человек", group: "Группа", supergroup: "Группа", channel: "Канал",
  organization: "Организация", project: "Проект" };

export function drawGraph(data, pick, selected, camera) {
  const model = networkLayout(data.nodes, data.edges);
  const view = camera || { x: 0, y: 0, zoom: 1, tilt: false, pitch: .56, yaw: .25 };
  const canvas = h("canvas", { class: "vera-net-lines", "aria-hidden": "true" });
  const ctx = canvas.getContext("2d");
  const nodesLayer = box("vera-net-nodes");
  const viewport = h("div", { class: "vera-net-viewport", role: "region", "aria-label": "Граф людей",
    tabIndex: 0 }, canvas, nodesLayer);
  const zoomLevel = h("output", { "aria-label": "Масштаб" });
  const zoomOut = tool("Отдалить", "min", () => zoom(view.zoom / STEP));
  const zoomIn = tool("Приблизить", "plus", () => zoom(view.zoom * STEP));
  const fitButton = tool("Показать весь граф на экране", "max", fit);
  const perspective = h("button", { type: "button", class: "plain vera-net-mode",
    title: "В режиме наклона тяните схему для вращения. Для перемещения удерживайте Shift.",
    onclick: () => { view.tilt = !view.tilt; requestDraw(); } }, "Наклон");
  const move = h("button", { type: "button", class: "plain vera-net-mode",
    title: "Переключить перетаскивание между перемещением и вращением",
    onclick: () => { view.pan = !view.pan; requestDraw(); } }, "Перемещение");
  const element = box("vera-net-canvas",
    box("vera-net-controls", box("vera-net-actions", zoomOut, zoomLevel, zoomIn, fitButton), perspective, move), viewport);
  const pointers = new Map();
  const pointsById = new Map(model.points.map(point => [point.data.id, point]));
  let width = 0, height = 0, frame = 0, hovered, focused, dragged, limitSamples = 20;

  for (const [index, p] of model.points.entries()) {
    const { id, name, type, degree, cluster } = p.data;
    const label = box("vera-net-label", name);
    const mark = box("vera-net-mark", type === "person" ? initials(name) || "?" : typeNames[type]?.[0] || "·");
    const node = h("button", { type: "button", class: "vera-net-node", "aria-label": name,
      title: [name, typeNames[type], degree != null && "Связей " + degree].filter(Boolean).join(" · "),
      onclick: () => pick(id),
      onpointerenter: () => { hovered = id; requestDraw(); },
      onpointerleave: () => { hovered = undefined; requestDraw(); },
      onfocus: () => { focused = id; requestDraw(); },
      onblur: () => { focused = undefined; requestDraw(); },
    }, mark, label);
    if (Number.isFinite(cluster)) node.style.setProperty("--net-node-color", `hsl(${(cluster * 137.5) % 360} 58% 52%)`);
    nodesLayer.append(node);
    Object.assign(p, { node, label, mark, order: model.points.length - index });
  }

  const requestDraw = () => { if (!frame) frame = requestAnimationFrame(draw); };
  const resize = new ResizeObserver(() => {
    if (!viewport.isConnected) { dispose(); return; }
    width = viewport.clientWidth;
    height = viewport.clientHeight;
    if (!width || !height) return;
    const ratio = Math.min(devicePixelRatio || 1, 2);
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    requestDraw();
  });
  resize.observe(viewport);

  function project(p, scale, angles) {
    const [cs, sn, cp, sp] = angles;
    const planeX = p.x * cs, planeY = p.y * cp + p.x * sn * sp;
    const z = p.y * sp - p.x * sn * cp;
    const depth = clamp(1 + z / (Math.hypot(model.halfWidth, model.halfHeight) * 3), .75, 1.25);
    return { x: width / 2 + view.x + planeX * scale * depth, y: height / 2 + view.y + planeY * scale * depth, depth };
  }

  function cameraGeometry() {
    const yaw = view.tilt ? view.yaw : 0, pitch = view.tilt ? view.pitch : 0;
    const scale = Math.max(.02, Math.min((width - 65) / (2 * model.halfWidth), (height - 65) / (2 * model.halfHeight)));
    return [scale * view.zoom, [Math.cos(yaw), Math.sin(yaw), Math.cos(pitch), Math.sin(pitch)]];
  }

  function addPhoto(point) {
    if (!point.data.has_avatar || point.photo) return;
    point.photo = h("img", { alt: "", decoding: "async",
      onerror: event => event.currentTarget.remove(), src: `api/vera/people/${point.data.id}/avatar` });
    point.mark.append(point.photo);
  }

  function draw() {
    frame = 0;
    if (!width || !height) return;
    const [scale, angles] = cameraGeometry();
    const active = hovered ?? focused ?? selected;
    const neighbors = new Set();
    for (const e of model.edges) {
      if (e.from.data.id === active) neighbors.add(e.to.data.id);
      if (e.to.data.id === active) neighbors.add(e.from.data.id);
    }
    for (const p of model.points) p.screen = project(p, scale, angles);
    ctx.clearRect(0, 0, width, height);
    const colors = getComputedStyle(viewport);
    ctx.strokeStyle = colors.getPropertyValue("--vera-net-edge").trim();
    let dashed;
    for (const { from, to, edge } of model.edges) {
      const direct = from.data.id === active || to.data.id === active;
      const weight = clamp(edge.weight ?? 0, 0, 1);
      ctx.globalAlpha = direct ? .6 + .35 * weight : active === undefined ? .13 + .26 * weight : .07 + .13 * weight;
      ctx.lineWidth = (direct ? 1.6 : .6) + 2.4 * weight;
      const isMembership = edge.predicate === "member_of";
      if (dashed !== isMembership) {
        dashed = isMembership;
        ctx.setLineDash(dashed ? [3, 3] : []);
      }
      ctx.beginPath();
      ctx.moveTo(from.screen.x, from.screen.y);
      ctx.lineTo(to.screen.x, to.screen.y);
      ctx.stroke();
    }

    const occupied = [], showLabels = view.zoom >= 1.6 ? 38 : width >= 560 ? 12 : 5;
    const lead = pointsById.get(active);
    const order = lead ? [lead, ...model.points.filter(p => p !== lead)] : model.points;
    for (const p of order) {
      const { id, name, degree } = p.data;
      const { x, y, depth } = p.screen;
      const main = id === active, chosen = id === selected;
      const side = clamp((14 + 4 * Math.log2(1 + (degree || 0))) * (.8 + .22 * Math.log2(view.zoom)) * depth, 14, 45);
      const onScreen = x > -12 && x < width + 12 && y > -12 && y < height + 12;
      p.node.hidden = !onScreen && id !== focused;
      if (!onScreen) continue;
      p.node.style.translate = `${x}px ${y}px`;
      p.node.style.setProperty("--net-point-size", side + "px");
      p.node.style.zIndex = main ? 2600 : chosen ? 2500 : neighbors.has(id) ? 1000 + p.order : p.order;
      p.node.setAttribute("aria-pressed", String(chosen));
      p.node.classList.toggle("vera-net-related", neighbors.has(id));
      p.node.classList.toggle("vera-net-inactive", active !== undefined && !main && !chosen && !neighbors.has(id));
      const halfName = Math.min(85, Math.max(21, name.length * 3.2));
      const label = [x - halfName, y + side / 2, x + halfName, y + side / 2 + 17];
      const clear = !occupied.some(r => label[0] < r[2] && r[0] < label[2] && label[1] < r[3] && r[1] < label[3]);
      const show = main || chosen || (occupied.length < showLabels && clear && (!lead || neighbors.has(id)));
      p.label.hidden = !show;
      if (show) occupied.push(label);
      if (main || chosen || view.zoom >= 2) addPhoto(p);
      else if (p.data.has_avatar && !p.photo && limitSamples > 0) {
        addPhoto(p);
        limitSamples--;
      }
    }
    zoomLevel.value = Math.round(view.zoom * 100) + "%";
    zoomOut.disabled = view.zoom <= MIN_ZOOM;
    zoomIn.disabled = view.zoom >= MAX_ZOOM;
    perspective.setAttribute("aria-pressed", String(view.tilt));
    move.hidden = !view.tilt;
    move.setAttribute("aria-pressed", String(Boolean(view.pan)));
    viewport.classList.toggle("vera-net-rotate", view.tilt && !view.pan);
  }

  function fit() {
    Object.assign(view, { zoom: 1, x: 0, y: 0, yaw: .25, pitch: .56 });
    requestDraw();
  }

  function moveView(dx, dy, rotate = false) {
    if (rotate) {
      view.yaw = clamp(view.yaw + dx * .009, -1, 1);
      view.pitch = clamp(view.pitch + dy * .009, -.18, 1.05);
    } else {
      view.x = clamp(view.x + dx, -width * view.zoom, width * view.zoom);
      view.y = clamp(view.y + dy, -height * view.zoom, height * view.zoom);
    }
    requestDraw();
  }

  function zoom(amount, x = width / 2, y = height / 2, offsetX = 0, offsetY = 0) {
    const next = clamp(amount, MIN_ZOOM, MAX_ZOOM), ratio = next / view.zoom;
    view.zoom = next;
    view.x += (x - width / 2 - view.x) * (1 - ratio);
    view.y += (y - height / 2 - view.y) * (1 - ratio);
    moveView(offsetX, offsetY);
  }

  function select(id, reveal = false) {
    selected = id;
    const point = pointsById.get(id);
    if (reveal && point && width && height) {
      const screen = project(point, ...cameraGeometry());
      if (screen.x < 40 || screen.x > width - 40 || screen.y < 40 || screen.y > height - 40) {
        moveView(width / 2 - screen.x, height / 2 - screen.y);
      }
    }
    requestDraw();
    return Boolean(point);
  }

  function position(e) {
    const rect = viewport.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  }

  viewport.onpointerdown = e => {
    if (e.button !== 0 || pointers.size >= 2) return;
    if (!pointers.size) dragged = false;
    pointers.set(e.pointerId, position(e));
  };
  viewport.onpointermove = e => {
    const before = pointers.get(e.pointerId);
    if (!before) return;
    const now = position(e), dx = now.x - before.x, dy = now.y - before.y;
    const other = [...pointers].find(([id]) => id !== e.pointerId)?.[1];
    if (!dragged && !other && Math.hypot(dx, dy) < 5) return;
    dragged = true;
    viewport.classList.add("vera-net-dragging");
    if (!viewport.hasPointerCapture(e.pointerId)) viewport.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, now);
    if (other) {
      const ratio = Math.hypot(now.x - other.x, now.y - other.y) / Math.max(1, Math.hypot(before.x - other.x, before.y - other.y));
      zoom(view.zoom * ratio, (before.x + other.x) / 2, (before.y + other.y) / 2, dx / 2, dy / 2);
    } else moveView(dx, dy, view.tilt && !view.pan && !e.shiftKey);
  };
  function end(e) {
    pointers.delete(e.pointerId);
    if (!pointers.size) viewport.classList.remove("vera-net-dragging");
  }
  viewport.onpointerup = viewport.onpointercancel = end;
  viewport.onpointerleave = e => { if (!viewport.hasPointerCapture(e.pointerId)) end(e); };
  viewport.addEventListener("click", e => { if (dragged && e.detail) e.stopPropagation(); }, true);
  viewport.addEventListener("wheel", e => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    const point = position(e);
    zoom(view.zoom * Math.exp(-clamp(e.deltaY, -160, 160) * .007), point.x, point.y);
  }, { passive: false });
  viewport.onkeydown = e => {
    if (e.target !== viewport) return;
    if (e.key === "+" || e.key === "=") zoom(view.zoom * STEP);
    else if (e.key === "-") zoom(view.zoom / STEP);
    else if (e.key === "0") fit();
    else if (keys[e.key]) moveView(keys[e.key][0] * 34, keys[e.key][1] * 34, view.tilt && !view.pan && !e.shiftKey);
    else return;
    e.preventDefault();
  };

  function dispose() {
    resize.disconnect();
    cancelAnimationFrame(frame);
  }
  return { element, select, camera: view, dispose };
}

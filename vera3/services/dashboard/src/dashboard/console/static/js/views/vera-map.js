/** Карта людей: камера, переходы, мышь, палец и клавиатура. Рисует `vera-map-paint`. */
import { box, h, tool } from "../kit.js";
import { mapInput } from "./vera-map-input.js";
import { orbitLayout } from "./vera-map-layout.js";
import { paint, readPalette } from "./vera-map-paint.js";
import { ageDays, summary } from "./vera-map-text.js";

const MAX_SCALE = 7, STEP = 1.4, MOVE_MS = 620, NARROW = 560;
const CLOSE_RING = 2;
const clamp = (n, low, high) => Math.max(low, Math.min(high, n));
const ease = t => 1 - (1 - t) ** 3;
const calm = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const HELP = "Стрелки — перейти к соседу, Enter — открыть, Shift и Enter — показать круги этого человека, "
  + "Escape — назад, плюс и минус — масштаб, ноль — вся карта.";

/** @param {{pick(id:number):void, center(id:number):void, back():void}} actions */
export function createMap(actions) {
  const canvas = h("canvas", { "aria-hidden": "true" });
  const tip = box("vera-map-tip");
  tip.hidden = true;
  const help = h("span", { id: "vera-map-help", class: "vera-map-spoken" }, HELP);
  const spoken = h("span", { class: "vera-map-spoken", role: "status" });
  const viewport = h("div", { class: "vera-map-viewport", role: "application", "aria-label": "Карта людей",
    "aria-describedby": help.id, tabIndex: 0 }, canvas, tip);
  const zoomOut = tool("Отдалить", "min", () => zoom(1 / STEP));
  const zoomIn = tool("Приблизить", "plus", () => zoom(STEP));
  const controls = box("vera-map-zoom", zoomIn, zoomOut, tool("Показать всю карту", "max", () => fit(true)));
  const element = box("vera-map-stage", viewport, controls, help, spoken);
  const ctx = canvas.getContext("2d"), photos = new Map();
  const scene = { width: 0, height: 0, camera: { k: 1, x: 0, y: 0 }, nodes: new Map(), related: new Map(), selected: null,
    cursor: null, circles: [], appear: 1, linked: 0, recent: () => true, center: null, layout: null };
  let frame = 0, moving, glide, palette, theme, linkedAt = 0, placed = false;

  const draw = () => {
    if (frame) return;
    viewport.dataset.still = ""; // до кадра прежние масштаб и сдвиг в data-атрибутах уже неверны
    frame = requestAnimationFrame(render);
  };

  function photoOf(node, px) {
    const { id, has_avatar: has } = node.person || node.about;
    if (!has) return null;
    let image = photos.get(id);
    if (!image && px >= 17) {
      image = h("img", { alt: "", decoding: "async", onload: draw, src: `api/vera/people/${id}/avatar` });
      photos.set(id, image);
    }
    return image?.complete && image.naturalWidth ? image : null;
  }

  function step(now) {
    if (moving) {
      const t = calm() ? 1 : clamp((now - moving) / MOVE_MS, 0, 1), e = ease(t);
      for (const [id, n] of scene.nodes) {
        for (const key of ["x", "y", "size", "alpha"]) n[key] = n.from[key] + (n.to[key] - n.from[key]) * e;
        if (t === 1 && n.leaving) scene.nodes.delete(id);
      }
      scene.appear = e;
      if (t === 1) moving = undefined;
    }
    if (glide) {
      const t = calm() ? 1 : clamp((now - glide.at) / (MOVE_MS * .75), 0, 1), e = ease(t);
      for (const key of ["k", "x", "y"]) scene.camera[key] = glide.from[key] + (glide.to[key] - glide.from[key]) * e;
      if (t === 1) glide = undefined;
    }
    scene.linked = calm() ? 1 : clamp((now - linkedAt) / 260, 0, 1);
    return moving || glide || scene.linked < 1;
  }

  function render(now) {
    frame = 0;
    if (!scene.width || !scene.layout) return;
    const more = step(now);
    if (!palette || theme !== document.body.className) {
      theme = document.body.className;
      palette = readPalette(viewport, scene.circles);
    }
    const named = paint(ctx, scene, palette, photoOf);
    const { k, x, y } = scene.camera;
    Object.assign(viewport.dataset, { scale: k.toFixed(4), x: x.toFixed(1), y: y.toFixed(1),
      named: named.length, people: scene.nodes.size, still: more ? "" : "yes" });
    zoomOut.disabled = k <= lowest() * 1.001;
    zoomIn.disabled = k >= MAX_SCALE;
    if (more) draw();
  }

  const lowest = () => (Math.min(scene.width, scene.height) / 2 - 6) / scene.layout.radius;

  /** На телефоне вся карта слишком мелкая: открываем близких, остальное — за краем и по кнопке. */
  function opening() {
    const close = scene.layout.bands.findLast(b => b.ring <= CLOSE_RING);
    if (scene.width >= NARROW || !close) return lowest();
    return Math.max(lowest(), (Math.min(scene.width, scene.height) / 2 - 4) / close.outer);
  }

  function moveTo(camera, smooth) {
    glide = undefined;
    if (smooth) glide = { at: performance.now(), from: { ...scene.camera }, to: camera };
    else Object.assign(scene.camera, camera);
    draw();
  }
  const fit = smooth => moveTo({ k: lowest(), x: 0, y: 0 }, smooth);

  function pan(dx, dy) {
    glide = undefined;
    const limit = scene.layout.radius * scene.camera.k;
    scene.camera.x = clamp(scene.camera.x + dx, -limit, limit);
    scene.camera.y = clamp(scene.camera.y + dy, -limit, limit);
    draw();
  }

  /** Масштаб вокруг точки экрана. @returns {boolean} изменился ли масштаб */
  function zoom(factor, x = scene.width / 2, y = scene.height / 2) {
    if (!scene.layout) return false;
    glide = undefined;
    const cam = scene.camera, k = clamp(cam.k * factor, lowest(), MAX_SCALE), ratio = k / cam.k;
    if (Math.abs(ratio - 1) < 1e-4) return false;
    cam.x += (x - scene.width / 2 - cam.x) * (1 - ratio);
    cam.y += (y - scene.height / 2 - cam.y) * (1 - ratio);
    cam.k = k;
    draw();
    return true;
  }

  const people = () => [...scene.nodes.values()].filter(n => !n.leaving && scene.recent(n.person));

  function hit(x, y, reach) {
    const { k, x: cx, y: cy } = scene.camera;
    const mx = (x - scene.width / 2 - cx) / k, my = (y - scene.height / 2 - cy) / k;
    let best = null, nearest = Infinity;
    for (const n of people()) {
      const away = Math.hypot(n.x - mx, n.y - my) - n.size / 2;
      if (away < reach / k && away < nearest) { nearest = away; best = n; }
    }
    return best?.person ?? null;
  }

  function hover(person, x, y) {
    tip.hidden = !person;
    viewport.classList.toggle("vera-map-over", Boolean(person));
    if (!person) return;
    tip.replaceChildren(h("b", {}, person.name), h("small", {}, summary(person, scene.circles[person.circle].name)));
    tip.style.left = clamp(x, 110, Math.max(110, scene.width - 110)) + "px";
    tip.style.top = y + "px";
    tip.classList.toggle("vera-map-tip-below", y < 90);
  }

  /** Человек оказывается на экране: сдвиг, а для мелкой точки ещё и приближение. */
  function reveal(id) {
    const n = scene.nodes.get(id);
    if (!n || !scene.width) return;
    const goal = n.to, cam = glide?.to ?? scene.camera, k = Math.max(cam.k, Math.min(MAX_SCALE, 20 / goal.size));
    const x = goal.x * k + cam.x, y = goal.y * k + cam.y;
    if (k === cam.k && Math.abs(x) < scene.width / 2 - 46 && Math.abs(y) < scene.height / 2 - 46) return;
    moveTo({ k, x: -goal.x * k, y: -goal.y * k }, true);
  }

  function walk(dx, dy) {
    const from = scene.nodes.get(scene.cursor ?? scene.selected) || { x: 0, y: 0 };
    let best = null, least = Infinity;
    for (const n of people()) {
      if (n === from) continue;
      const x = n.to.x - from.x, y = n.to.y - from.y, along = x * dx + y * dy, across = Math.abs(x * dy - y * dx);
      if (along <= 1 || across > along * 1.6) continue;
      const cost = along + across * 2;
      if (cost < least) { least = cost; best = n; }
    }
    if (!best) return;
    scene.cursor = best.person.id;
    spoken.textContent = `${best.person.name}. ${summary(best.person, scene.circles[best.person.circle].name)}`;
    reveal(scene.cursor);
    draw();
  }

  const stop = mapInput(viewport, { hit, hover, pan, zoom, walk, fit: () => fit(true), back: actions.back,
    pick: person => { scene.cursor = null; actions.pick(person.id); },
    open: around => {
      const id = scene.cursor ?? scene.selected;
      if (id != null) (around ? actions.center : actions.pick)(id);
    },
    blur: () => { scene.cursor = null; hover(null); draw(); } });

  /** @param {{center:object, people:object[], circles:object[]}} data @param {number|null} only раскрытый круг */
  function show(data, only = null, sameCenter = true) {
    const shown = only === null ? data.people : data.people.filter(p => p.circle === only);
    scene.layout = orbitLayout(shown, data.circles.findIndex(c => c.other));
    scene.circles = data.circles;
    scene.center = { x: 0, y: 0, size: 64, alpha: 1, name: data.center.id === data.owner_id ? "Вы" : data.center.name, about: data.center };
    palette = undefined;
    const old = scene.nodes;
    scene.nodes = new Map();
    for (const person of shown) {
      const place = scene.layout.places.get(person.id), was = old.get(person.id);
      const from = was ? { x: was.x, y: was.y, size: was.size, alpha: was.alpha }
        : { x: place.x * .35, y: place.y * .35, size: place.size, alpha: 0 };
      scene.nodes.set(person.id, { person, name: person.name, from, to: { ...place, alpha: 1 }, ...from });
    }
    for (const [id, was] of old) {
      if (scene.nodes.has(id) || !sameCenter) continue;
      const from = { x: was.x, y: was.y, size: was.size, alpha: was.alpha };
      scene.nodes.set(id, { ...was, leaving: true, from, to: { ...from, x: was.x * 1.25, y: was.y * 1.25, alpha: 0 } });
    }
    moving = performance.now();
    scene.appear = 0;
    scene.cursor = null;
    hover(null);
    if (scene.width) moveTo({ k: opening(), x: 0, y: 0 }, placed);
    placed = Boolean(scene.width);
    draw();
  }

  const resize = new ResizeObserver(() => {
    const { clientWidth: width, clientHeight: height } = viewport;
    if (!width || !height) return;
    const ratio = Math.min(devicePixelRatio || 1, 2);
    Object.assign(scene, { width, height });
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    if (scene.layout) {
      if (!placed) moveTo({ k: opening(), x: 0, y: 0 }, false);
      placed = true;
      scene.camera.k = Math.max(scene.camera.k, lowest());
    }
    draw();
  });
  resize.observe(viewport);
  const themes = new MutationObserver(draw);
  themes.observe(document.body, { attributes: true, attributeFilter: ["class"] });

  return {
    element, show, reveal,
    has: id => Boolean(scene.nodes.get(id) && !scene.nodes.get(id).leaving),
    /** @param {[number, number][]} related собеседники выбранного и вес связи от 0 до 1 */
    select(id, related = []) {
      scene.selected = id;
      scene.related = new Map(related);
      linkedAt = performance.now();
      draw();
    },
    since(days) { scene.recent = days ? p => ageDays(p.last_at) <= days : () => true; draw(); },
    dispose() {
      resize.disconnect();
      themes.disconnect();
      stop();
      cancelAnimationFrame(frame);
      frame = -1; // «кадр уже заказан»: догрузившееся фото снятую карту не нарисует
    },
  };
}

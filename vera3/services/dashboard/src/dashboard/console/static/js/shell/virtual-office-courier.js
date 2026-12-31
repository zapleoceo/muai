/** Почта студии. Снимок при открытии задаёт отсечку, движение запускают только новые публичные события. */
import { h } from "../dom.js";
import { utcMs } from "../format.js";
import { svg } from "../kit.js";

const AGE = 90_000, LANES = 2, LIMIT = 8;
const status = new Map([["offered", "ожидает приёма"], ["accepted", "принято"], ["done", "завершено"]]);
const number = e => Number.isSafeInteger(e.task_number) && e.task_number > 0 ? String(e.task_number) : "";
const card = e => JSON.stringify([e.room, e.task_id]);
const offer = e => JSON.stringify([card(e), e.offer_id, e.from, e.to]);
const key = e => e.offer_id ? e.kind + offer(e) : e.id;
const distance = (a, b) => Math.hypot(b[0] - a[0], b[1] - a[1]);
const towards = (a, b, n) => a.map((v, i) => v + (b[i] - v) * n / distance(a, b));
const point = p => p.map(x => x.toFixed(1)).join(" ");

// Скругляем повороты направляющей. Папка всё время опирается на неё, без дуги над столами.
function track(points) {
  const path = [points[0]];
  for (const p of points.slice(1)) if (distance(path.at(-1), p) > .5) path.push(p);
  let d = "M" + point(path[0]);
  for (let i = 1; i < path.length - 1; i++) {
    const a = path[i - 1], p = path[i], b = path[i + 1];
    const r = Math.min(15, distance(p, a) / 2, distance(p, b) / 2);
    d += " L" + point(towards(p, a, r)) + " Q" + point(p) + " " + point(towards(p, b, r));
  }
  return d + " L" + point(path.at(-1));
}

// Ближайший свободный промежуток между рядами или колонками.
function aisle(bands, goal, size, clearance) {
  let end = 0;
  const gaps = [];
  for (const [lo, hi] of [...bands.sort((a,b) => a[0] - b[0]), [size, size]]) {
    const mid = (lo + end) / 2;
    if (lo - end >= 4 && mid >= clearance && size - mid >= clearance) gaps.push(mid);
    end = Math.max(hi, end);
  }
  if (!gaps.length) gaps.push(clearance, size - clearance);
  return gaps.sort((a, b) => Math.abs(a - goal) - Math.abs(b - goal))[0];
}

function route(scene, box, a, b, local) {
  if (local) return track([a, b]);
  const bounds = sel => [...scene.querySelectorAll(sel)].map(n => n.getBoundingClientRect()).filter(r => r.width);
  const rows = bounds(".vo-place, [data-seat], .vo-hall > h3, .vo-hall:not(:has([data-seat]))")
    .map(r => [r.top - box.top, r.bottom - box.top]);
  const y = pos => aisle(rows, pos, box.height, 23);
  const exit = y(a[1]), entry = y(b[1]);
  const path = [a, [a[0], exit]];
  if (exit !== entry) {
    const desks = bounds(".vo-bench");
    const cols = (desks.length ? desks : bounds("[data-seat]")).map(r => [r.left - box.left, r.right - box.left]);
    const x = aisle(cols, (a[0] + b[0]) / 2, box.width, 30);
    path.push([x, exit], [x, entry]);
  }
  return track([...path, [b[0], entry], b]);
}

function travel(layer, scene, box, a, b, id, local) {
  const d = route(scene, box, a, b, local);
  const rail = svg("path", {d});
  const guide = svg("svg", {class:"vo-mail-track"}, rail, svg("path", {d}));
  const folder = h("span", {class:"vo-mail-folder"}, id ? "№" + id : "");
  const packet = h("div", {class:"vo-mail-packet"}, guide, folder);
  layer.append(packet);
  folder.style.offsetPath = 'path("' + d + '")';
  const duration = local ? 760 : Math.min(2600, 1250 + rail.getTotalLength() * 1.35);
  const turn = b[0] >= a[0] ? 1 : -1;
  const rest = Math.min(.78, Math.max(.43, 24 / folder.offsetWidth)), lifted = local ? .76 : 1;
  const frame = (offset, progress, lift, angle, scale, easing) => ({
    offset, offsetDistance:progress + "%", transform:"translateY(-" + lift + "px) rotate(" + turn * angle + "deg) scale(" + scale + ")",
    filter:"drop-shadow(0 " + (lift + 1) + "px " + (lift + 1) + "px #2d221b52)", easing,
  });
  const run = folder.animate([
    frame(0, 0, 0, 0, rest, "ease-out"), frame(.12, 0, 3, -4, lifted, "cubic-bezier(.42,0,.32,1)"),
    frame(.79, 96, 2, 2, lifted, "ease-out"), frame(.9, 100, 2, 0, lifted * .9, "ease-in-out"),
    frame(1, 100, 0, 0, rest, "linear"),
  ], {duration, fill:"both"});
  guide.animate([{opacity:0}, {opacity:1, offset:.12}, {opacity:1, offset:.8}, {opacity:0}], duration);
  return {run, packet};
}

export function officeCourier(scene, {shown = () => true, news = () => {}, onPose = () => {}} = {}) {
  const layer = h("div", {class:"vo-courier", "aria-hidden":"true"});
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const seen = new Map(), queue = [], moving = new Set();
  let ready = false, newest = 0, frame = 0, closed = false;
  const hidden = () => closed || document.hidden || !layer.isConnected || !shown();
  const tray = (seat, kind) => scene.querySelector('[data-seat="' + CSS.escape(seat) + '"] [data-tray="' + kind + '"]');
  const centre = (node, box) => {
    const r = node.getBoundingClientRect();
    return [r.left + r.width / 2 - box.left, r.top + r.height / 2 - box.top];
  };

  function finish(job, arrived) {
    if (!moving.delete(job)) return;
    job.packet.remove();
    job.run.cancel();
    for (const item of job.held) item.removeAttribute("data-courier-held");
    if (arrived && !job.landed) onPose(job.event.to, job.local ? "work" : "in");
  }

  function stop() {
    cancelAnimationFrame(frame);
    frame = newest = queue.length = 0;
    ready = false;
    seen.clear();
    for (const job of moving) finish(job, false);
  }

  function watch() {
    frame = 0;
    if (hidden() || reduced.matches) return stop();
    const box = layer.getBoundingClientRect();
    for (const job of moving) {
      const {source, target, a, b} = job;
      if (!source.isConnected || !target.isConnected || box.width !== job.box.width || box.height !== job.box.height ||
          distance(a, centre(source, box)) > 1 || distance(b, centre(target, box)) > 1) return stop();
      if (job.run.playState !== "finished") continue;
      if (job.next && !job.landed) {
        job.landed = performance.now() + 145;
        onPose(job.event.to, "in");
        job.next.atTray = true;
      }
      if (!job.landed || performance.now() >= job.landed) finish(job, true);
    }
    if (queue.length && moving.size < LANES) pump();
    else if (moving.size) frame = requestAnimationFrame(watch);
  }

  function pump() {
    while (queue.length && moving.size < LANES) {
      const i = queue.findIndex(e => ![...moving].some(j => card(j.event) === card(e) ||
        [j.event.from, j.event.to].some(seat => seat === e.from || seat === e.to)));
      if (i < 0) break;
      const [event] = queue.splice(i, 1), local = event.kind === "accepted", id = number(event);
      const start = local ? event.to : event.from;
      const source = tray(start, local ? "in" : "out"), target = tray(event.to, local ? "work" : "in");
      if (!source?.offsetWidth || !target?.offsetWidth) continue;
      const box = layer.getBoundingClientRect(), a = centre(source, box), b = centre(target, box);
      if (distance(a, b) < 2) continue;
      moving.add({...travel(layer, scene, box, a, b, id, local), source, target, box, a, b, event, local, held:new Set()});
      if (!event.atTray) onPose(start, local ? "in" : "out");
    }
    for (const job of moving) {
      const {event, source, target} = job;
      if (!job.local) job.next = queue.find(e => e.kind === "accepted" && e.offer_id && offer(event) === offer(e));
      for (const t of [source, target, job.next && tray(event.to, "work")]) {
        const top = t && t.querySelector("[data-folder]");
        if (top && (!top.dataset.folder || top.dataset.folder === number(event)) && !job.held.has(top)) {
          top.setAttribute("data-courier-held", "");
          job.held.add(top);
        }
      }
    }
    if (moving.size && !frame) frame = requestAnimationFrame(watch);
  }

  function update(events, now = Date.now()) {
    if (hidden() || !Array.isArray(events)) return stop();
    const fresh = [], current = new Map();
    for (const [key, at] of seen) if (now - at > AGE) seen.delete(key);
    for (const e of events) {
      const at = utcMs(e?.at);
      if (!e?.id || !e.room || !e.task_id || !e.from || !e.to || !status.has(e.kind) ||
          at === null || now < at || now - at > AGE) continue;
      const id = key(e);
      if (ready && !seen.has(id) && at >= newest) fresh.push(e);
      seen.set(id, at);
      current.set(id, number(e));
    }
    ready = true;
    // Снятый с показа номер не остаётся ни на рельсе, ни в очереди.
    const visible = e => current.get(key(e)) === number(e);
    for (const job of moving) if (!visible(job.event)) finish(job, false);
    for (let i = queue.length - 1; i >= 0; --i) if (!visible(queue[i])) queue.splice(i, 1);
    for (const at of seen.values()) newest = Math.max(newest, at);
    fresh.sort((a,b) => utcMs(a.at) - utcMs(b.at) || Number(b.kind === "offered") - Number(a.kind === "offered"));
    const accepted = new Set(fresh.filter(e => e.kind === "accepted" && e.offer_id).map(offer));
    const list = fresh.filter(e => e.kind !== "offered" || e.active === true || accepted.has(offer(e)));
    if (!list.length) return pump();
    const last = list.at(-1);
    news("Задание" + (number(last) ? " №" + number(last) : "") + " " + status.get(last.kind));
    if (reduced.matches || !CSS.supports("offset-path", 'path("M0 0L1 1")')) return;
    queue.push(...list.filter(e => e.kind !== "done").slice(0, LIMIT - queue.length).map(e => ({...e})));
    pump();
  }

  reduced.addEventListener("change", stop);
  document.addEventListener("visibilitychange", stop);
  return {layer, update, stop, destroy() {
    closed = true;
    stop();
    reduced.removeEventListener("change", stop);
    document.removeEventListener("visibilitychange", stop);
    layer.remove();
  }};
}

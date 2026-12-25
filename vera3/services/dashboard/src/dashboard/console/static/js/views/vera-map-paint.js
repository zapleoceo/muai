/** Рисование карты людей на canvas: секторы, кольца, связи, кружки и подписи без наложений. */
import { NAME_BAND } from "./vera-map-layout.js";
import { ageDays, initials, RING_NAMES, shortName } from "./vera-map-text.js";

const TAU = Math.PI * 2;
const CELL = 48;
const PHOTO_FROM = 17;
/** Порядок подобран проверкой: соседние сектора различимы и при дальтонизме в обеих темах. */
const SERIES = ["--s7", "--s3", "--s6", "--s1", "--s2", "--s4", "--s8"];

/** Токен цвета каждого круга; родным всегда свой, «Остальным» — нейтральный. */
export function circleTokens(circles) {
  let next = 0;
  return circles.map(c => c.other ? "--muted" : c.name === "Семья" ? "--s5" : SERIES[next++ % SERIES.length]);
}

export function readPalette(element, circles) {
  const css = getComputedStyle(element);
  const value = name => css.getPropertyValue(name).trim();
  return { colors: circleTokens(circles).map(value), ink: value("--ink"), muted: value("--muted"), solid: value("--elevated"), accent: value("--accent"),
    line: value("--line"), font: css.fontFamily, dark: document.body.classList.contains("dark") };
}

/** Занятые прямоугольники на сетке: проверка подписи не перебирает всех людей. */
class Occupied {
  cells = new Map();
  *keys([x0, y0, x1, y1]) {
    for (let x = Math.floor(x0 / CELL); x <= Math.floor(x1 / CELL); x++)
      for (let y = Math.floor(y0 / CELL); y <= Math.floor(y1 / CELL); y++) yield x * 10007 + y;
  }
  add(rect, owner) {
    for (const key of this.keys(rect)) {
      const list = this.cells.get(key);
      if (list) list.push([rect, owner]); else this.cells.set(key, [[rect, owner]]);
    }
  }
  free(rect, owner) {
    for (const key of this.keys(rect)) for (const [r, who] of this.cells.get(key) || []) {
      if (who !== owner && rect[0] < r[2] && r[0] < rect[2] && rect[1] < r[3] && r[1] < rect[3]) return false;
    }
    return true;
  }
}

function disc(ctx, x, y, radius) {
  ctx.beginPath();
  ctx.arc(x, y, radius, 0, TAU);
}

function backdrop(ctx, scene, palette, k) {
  const { sectors, bands, reach } = scene.layout;
  for (const s of sectors) {
    const glow = ctx.createRadialGradient(0, 0, 0, 0, 0, reach * k);
    glow.addColorStop(0, "transparent");
    glow.addColorStop(1, palette.colors[s.circle]);
    ctx.globalAlpha = (palette.dark ? .17 : .12) * scene.appear;
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.moveTo(0, 0);
    ctx.arc(0, 0, reach * k, s.from + .012, s.to - .012);
    ctx.fill();
  }
  ctx.strokeStyle = palette.muted;
  ctx.lineWidth = 1;
  for (const band of bands) {
    ctx.globalAlpha = .2 * scene.appear;
    disc(ctx, 0, 0, band.outer * k);
    ctx.stroke();
  }
}

function links(ctx, scene, palette, at) {
  const from = scene.selected != null && scene.nodes.get(scene.selected);
  if (!from) return;
  const a = at(from), color = palette.accent;
  const line = (to, alpha, width) => {
    const b = at(to);
    ctx.globalAlpha = alpha * scene.linked;
    ctx.lineWidth = width;
    ctx.beginPath();
    ctx.moveTo(a.x, a.y);
    ctx.quadraticCurveTo((a.x + b.x) * .28, (a.y + b.y) * .28, b.x, b.y);
    ctx.stroke();
  };
  ctx.strokeStyle = color;
  ctx.lineCap = "round";
  for (const [id, weight] of scene.related) {
    const to = scene.nodes.get(id);
    if (to && !to.leaving) line(to, .35 + .5 * weight, 1 + 2.5 * weight);
  }
  line({ x: 0, y: 0 }, .8, 2);
}

function face(ctx, node, p, px, palette, photo) {
  const color = node.person ? palette.colors[node.person.circle] : palette.accent;
  ctx.fillStyle = palette.solid;
  disc(ctx, p.x, p.y, px / 2);
  ctx.fill();
  if (photo) {
    ctx.save();
    ctx.clip();
    ctx.drawImage(photo, p.x - px / 2, p.y - px / 2, px, px);
    ctx.restore();
  } else {
    const alpha = ctx.globalAlpha;
    ctx.globalAlpha = alpha * .26;
    ctx.fillStyle = color;
    ctx.fill();
    ctx.globalAlpha = alpha;
    ctx.fillStyle = palette.ink;
    ctx.font = `600 ${Math.max(8, px / 2.8)}px ${palette.font}`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(initials(node.name), p.x, p.y + .5);
  }
  disc(ctx, p.x, p.y, px / 2);
  ctx.strokeStyle = color;
  ctx.lineWidth = px > 30 ? 2.5 : 1.75;
  ctx.stroke();
}

/** Название круга вдоль дуги; в нижней половине текст не переворачивается. */
function arcName(ctx, text, mid, room, radius) {
  const widths = Array.from(text, ch => ctx.measureText(ch).width);
  const total = widths.reduce((a, b) => a + b, 0) / radius;
  if (total > room) return false;
  const below = Math.sin(mid) > 0, turn = below ? -1 : 1;
  let angle = mid - turn * total / 2;
  Array.from(text).forEach((ch, i) => {
    const step = widths[i] / radius;
    angle += turn * step / 2;
    ctx.save();
    ctx.rotate(angle + (below ? -Math.PI / 2 : Math.PI / 2));
    ctx.fillText(ch, 0, below ? radius : -radius);
    ctx.restore();
    angle += turn * step / 2;
  });
  return true;
}

/** Подпись у кружка: снизу, сверху или сбоку, где свободно; `strong` рисуется всегда. */
function caption(ctx, texts, p, gap, taken, owner, palette, strong) {
  ctx.font = `${strong ? 600 : 500} ${strong ? 12.5 : 11.5}px ${palette.font}`;
  const height = strong ? 17 : 15;
  for (const [i, text] of texts.entries()) {
    const half = ctx.measureText(text).width / 2 + 4;
    const rects = [[p.x, p.y + gap], [p.x, p.y - gap - height], [p.x + gap + half, p.y - height / 2],
      [p.x - gap - half, p.y - height / 2]].map(([x, y]) => [x - half, y, x + half, y + height]);
    const rect = rects.find(r => taken.free(r, owner)) || (strong && i === texts.length - 1 && rects[0]);
    if (!rect) continue;
    taken.add(rect, owner);
    ctx.globalAlpha *= strong ? .94 : .6;
    ctx.fillStyle = palette.solid;
    ctx.beginPath();
    ctx.roundRect(rect[0], rect[1], half * 2, height, 5);
    ctx.fill();
    ctx.globalAlpha = 1;
    ctx.fillStyle = palette.ink;
    ctx.fillText(text, rect[0] + half, rect[1] + height / 2 + .5);
    return true;
  }
  return false;
}

/** @returns {number[]} кто подписан на этом кадре */
export function paint(ctx, scene, palette, photoOf) {
  const { width, height, camera: { k, x: cx, y: cy } } = scene;
  const at = p => ({ x: p.x * k, y: p.y * k });
  ctx.clearRect(0, 0, width, height);
  ctx.save();
  ctx.translate(width / 2 + cx, height / 2 + cy);
  backdrop(ctx, scene, palette, k);
  links(ctx, scene, palette, at);
  const left = -width / 2 - cx, top = -height / 2 - cy;
  const active = scene.selected ?? null, taken = new Occupied(), shown = [];
  const nodes = [...scene.nodes.values()].reverse();
  for (const node of [...nodes, scene.center]) {
    const p = at(node), px = node.size * k;
    if (p.x < left - px || p.x > left + width + px || p.y < top - px || p.y > top + height + px) continue;
    const { person } = node, main = node === scene.center || person?.id === active || person?.id === scene.cursor;
    const related = !main && scene.related.has(person.id), quiet = node.leaving || (person && !scene.recent(person));
    const age = person ? ageDays(person.last_at) : 0;
    const base = quiet ? .07 : main || related ? 1 : px >= PHOTO_FROM ? 1 : age <= 31 ? 1 : age <= 365 ? .8 : .45;
    ctx.globalAlpha = node.alpha * base * (active !== null && !main && !related ? .3 : 1);
    if (px >= PHOTO_FROM) face(ctx, node, p, px, palette, photoOf(node, px));
    else {
      ctx.fillStyle = palette.colors[person.circle];
      disc(ctx, p.x, p.y, Math.max(1.3, px / 2));
      ctx.fill();
    }
    if (main && node !== scene.center) {
      ctx.globalAlpha = 1;
      ctx.strokeStyle = palette.accent;
      ctx.lineWidth = 2.5;
      disc(ctx, p.x, p.y, Math.max(6, px / 2 + 4));
      ctx.stroke();
    }
    if (quiet) continue;
    if (px >= 4 && (active === null || main || related)) taken.add([p.x - px / 2, p.y - px / 2, p.x + px / 2, p.y + px / 2], node);
    shown.push({ node, p, px, rank: main ? 0 : related ? 1 : 2 });
  }
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  const named = [];
  if (scene.appear > .6) {
    shown.reverse().sort((a, b) => a.rank - b.rank);
    for (const { node, p, px, rank } of shown) {
      if (rank === 2 && (active !== null || px < PHOTO_FROM)) continue;
      ctx.globalAlpha = 1;
      const texts = [...new Set([node.name, shortName(node.name), node.name.trim().split(/\s+/)[0]])];
      const gap = Math.max(px / 2, rank ? 0 : 6) + 4;
      if (caption(ctx, texts, p, gap, taken, node, palette, rank === 0) && node.person) named.push(node.person.id);
    }
  }
  names(ctx, scene, palette, taken);
  ctx.restore();
  return named;
}

function names(ctx, scene, palette, taken) {
  const { layout, camera: { k }, circles, appear } = scene;
  ctx.font = `600 12.5px ${palette.font}`;
  ctx.fillStyle = palette.ink;
  const fits = NAME_BAND * k >= 13; // уже строки текста названия остаются только на кнопках над картой
  for (const s of layout.sectors) {
    ctx.globalAlpha = appear;
    const { name, count } = circles[s.circle], room = s.to - s.from - .03;
    if (fits) arcName(ctx, `${name} · ${count}`, s.mid, room, layout.names * k)
      || arcName(ctx, name, s.mid, room, layout.names * k);
  }
  ctx.font = `500 11px ${palette.font}`;
  ctx.fillStyle = palette.muted;
  for (const band of layout.bands) {
    if (band.dust) continue; // то же кольцо, название уже стоит у секторов
    const y = -band.outer * k, half = ctx.measureText(RING_NAMES[band.ring]).width / 2 + 3;
    const rect = [-half, y - 8, half, y + 8];
    if (!taken.free(rect, band)) continue;
    taken.add(rect, band);
    ctx.globalAlpha = .85 * appear;
    ctx.fillStyle = palette.solid;
    ctx.beginPath();
    ctx.roundRect(-half, y - 8, half * 2, 16, 8);
    ctx.fill();
    ctx.globalAlpha = appear;
    ctx.fillStyle = palette.muted;
    ctx.fillText(RING_NAMES[band.ring], 0, y + .5);
  }
}

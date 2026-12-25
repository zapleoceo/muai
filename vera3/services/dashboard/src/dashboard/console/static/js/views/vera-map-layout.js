/** Раскладка карты людей: кольцо — близость, сектор — круг общения. Чистый расчёт, без DOM.
    Два самых близких кольца раздвигаются по окружности, остальные заполняют свой сектор рядами.
    Дальние знакомые без круга лежат внешним кольцом по всей окружности: в секторе они заняли бы полкарты. */
const TAU = Math.PI * 2;
const TOP = -Math.PI / 2;
/** Просвет сверху: в нём стоят названия колец. */
const AXIS = .3;
const MIN_SECTOR = .34;
const FAR = 4;
/** Полоса с названиями кругов между секторами и внешним кольцом. */
export const NAME_BAND = 38;
/** Диаметр кружка, шаг по окружности и шаг между рядами для каждого кольца. */
const SPECS = [
  { size: 56, step: 128, row: 74 },
  { size: 44, step: 88, row: 62 },
  { size: 27, step: 43, row: 45 },
  { size: 13, step: 19, row: 19 },
  { size: 6.5, step: 9.5, row: 9.5 },
];
const FIRST_RADIUS = 126;
const BAND_GAP = 14;

/** Раздвинуть отсортированные углы по кругу так, чтобы между соседями было не меньше `gap`. */
export function spread(angles, gap) {
  const count = angles.length;
  if (count < 2) return angles;
  const room = Math.min(gap, TAU / count);
  const out = [...angles];
  for (let pass = 0; pass < 60; pass++) {
    let moved = false;
    for (let i = 0; i < count; i++) {
      const next = (i + 1) % count;
      const lack = room - (out[next] + (next === 0 ? TAU : 0) - out[i]);
      if (lack <= 1e-4) continue;
      out[i] -= lack / 2;
      out[next] += lack / 2;
      moved = true;
    }
    if (!moved) break;
  }
  return out;
}

function sectorsOf(people) {
  const byCircle = new Map();
  for (const person of people) {
    if (!byCircle.has(person.circle)) byCircle.set(person.circle, []);
    byCircle.get(person.circle).push(person);
  }
  const sectors = [...byCircle].sort((a, b) => a[0] - b[0]).map(([circle, members]) => {
    const count = [0, 0, 0, 0, 0];
    for (const p of members) count[p.ring]++;
    return { circle, members, need: Math.max(count[2] * .16, count[3] * .05, Math.sqrt(count[4]) * .045, count[1] * .12) };
  });
  const free = TAU - AXIS - MIN_SECTOR * sectors.length;
  const total = sectors.reduce((sum, s) => sum + s.need, 0) || 1;
  let angle = TOP + AXIS / 2;
  for (const sector of sectors) {
    sector.from = angle;
    angle += MIN_SECTOR + free * (total === 1 && !sector.need ? 1 / sectors.length : sector.need / total);
    sector.to = angle;
    sector.mid = (sector.from + angle) / 2;
  }
  return sectors;
}

/** @returns {number} радиус последнего ряда */
function fillRows(sector, members, ring, start, place, even = false) {
  const { step, row } = SPECS[ring];
  const pad = Math.min(.05, (sector.to - sector.from) * .12);
  const arc = sector.to - sector.from - pad * 2;
  let radius = start, index = 0;
  while (index < members.length) {
    const room = Math.max(1, Math.floor(arc * radius / step));
    const line = members.slice(index, index + room);
    const gap = even ? arc / line.length : Math.min(arc / line.length, step * 1.5 / radius);
    line.forEach((p, i) => place(p, sector.mid + (i - (line.length - 1) / 2) * gap, radius));
    index += line.length;
    radius += row;
  }
  return radius - row;
}

/** @param {{id:number, ring:number, circle:number}[]} people по убыванию близости
    @param {number} [other] номер круга «Другие люди» */
export function orbitLayout(people, other = -1) {
  const isDust = p => p.ring === FAR && p.circle === other;
  const placed = people.filter(p => !isDust(p)), dust = people.filter(isDust);
  const places = new Map(), bands = [], sectors = sectorsOf(placed);
  const alone = sectors.length === 1; // раскрытый круг занимает всю окружность
  const place = (p, angle, radius) => places.set(p.id, {
    x: Math.cos(angle) * radius, y: Math.sin(angle) * radius, angle, radius, size: SPECS[p.ring].size });
  let edge = FIRST_RADIUS - SPECS[0].size / 2 - BAND_GAP;
  for (let ring = 0; ring < SPECS.length; ring++) {
    if (!placed.some(p => p.ring === ring)) continue;
    const { size, step } = SPECS[ring];
    let start = edge + BAND_GAP + size / 2, last = start;
    if (ring < 2) {
      const members = sectors.flatMap(s => s.members.filter(p => p.ring === ring).map((p, i, all) => ({
        p, angle: s.mid + (i - (all.length - 1) / 2) * (alone ? (s.to - s.from) / all.length : .3) })));
      members.sort((a, b) => a.angle - b.angle);
      start = last = Math.max(start, members.length * step / TAU);
      const angles = spread(members.map(m => m.angle), step / start);
      members.forEach((m, i) => place(m.p, angles[i], start));
    } else {
      for (const sector of sectors) {
        last = Math.max(last, fillRows(sector, sector.members.filter(p => p.ring === ring), ring, start, place, alone));
      }
    }
    const label = ring < 2 ? 18 : ring === 2 ? 12 : 0;
    bands.push({ ring, inner: start - size / 2 - BAND_GAP / 2, outer: last + size / 2 + label + BAND_GAP / 2 });
    edge = last + size / 2 + label;
  }
  const names = Math.max(FIRST_RADIUS, edge) + NAME_BAND / 2;
  let radius = names + NAME_BAND / 2;
  if (dust.length) {
    const ring = { from: TOP, to: TOP + TAU, mid: TOP + Math.PI };
    const outer = fillRows(ring, dust, FAR, radius + SPECS[FAR].size, place) + SPECS[FAR].size;
    bands.push({ ring: FAR, inner: radius, outer, dust: sectors.length > 0 });
    radius = outer;
  }
  return { places, bands, names, radius, reach: edge,
    sectors: sectors.map(({ circle, from, to, mid }) => ({ circle, from, to, mid })) };
}

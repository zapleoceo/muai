/** Графики пульта: столбцы и горизонтальные полосы в SVG, подсказка при наведении,
 * скрытая таблица для чтения с экрана. Подписи — только textContent. */
import { h } from "./dom.js";

const NS = "http://www.w3.org/2000/svg";
const BAR_MAX = 24;
const GAP = 2;

function el(tag, attrs = {}, text) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  if (text !== undefined) node.textContent = text;
  return node;
}

/** Столбец со скруглённым концом данных и прямым углом у базовой линии. */
function column(x, y, w, hgt) {
  const r = Math.min(4, w / 2, hgt);
  if (hgt <= 0) return "";
  return `M${x},${y + hgt}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + hgt}Z`;
}

function rowBar(x, y, w, hgt) {
  const r = Math.min(4, hgt / 2, w);
  if (w <= 0) return "";
  return `M${x},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + hgt - r}Q${x + w},${y + hgt} ${x + w - r},${y + hgt}H${x}Z`;
}

function niceMax(value) {
  if (value <= 4) return Math.max(value, 1);
  const step = 10 ** Math.floor(Math.log10(value));
  return Math.ceil(value / step) * step;
}

let tip;
function showTip(event, head, rows) {
  tip ??= document.body.appendChild(h("div", { class: "tip", role: "tooltip" }));
  tip.replaceChildren(h("div", { class: "head" }, head), ...rows.map(([color, label, value]) => {
    const key = h("i", {});
    key.style.background = color;
    return h("div", { class: "row" }, key, h("b", {}, value), h("span", { class: "muted" }, label));
  }));
  tip.hidden = false;
  const box = tip.getBoundingClientRect();
  tip.style.left = `${Math.min(event.clientX + 14, innerWidth - box.width - 8)}px`;
  tip.style.top = `${Math.max(event.clientY - box.height - 12, 8)}px`;
}
const hideTip = () => { if (tip) tip.hidden = true; };

function table(caption, head, rows) {
  return h("table", { class: "sr-table" }, h("caption", {}, caption),
    h("tr", {}, ...head.map((c) => h("th", {}, c))),
    ...rows.map((r) => h("tr", {}, ...r.map((c) => h("td", {}, String(c))))));
}

/** Перерисовка по ширине контейнера: текст в SVG не растягивается. */
function responsive(host, draw) {
  let last = 0;
  const observer = new ResizeObserver(() => {
    if (last && !host.isConnected) return observer.disconnect();
    const width = Math.floor(host.clientWidth);
    if (width && width !== last) {
      last = width;
      draw(width);
    }
  });
  observer.observe(host);
  return host;
}

function legend(series) {
  return h("div", { class: "legend" }, ...series.map((s) => {
    const key = h("i", {});
    key.style.background = s.color;
    return h("span", {}, key, s.label);
  }));
}

/**
 * Сгруппированные столбцы по оси X.
 * @param {{labels: string[], tick: (i: number) => string|null, series: {label: string, color: string, values: number[]}[],
 *          height?: number, reference?: {value: number, label: string}, max?: number, format?: (v: number) => string,
 *          caption: string}} spec
 */
export function columns(spec) {
  const height = spec.height ?? 180;
  const format = spec.format ?? String;
  const host = h("div", { class: "chart" });
  responsive(host, (width) => {
    const left = 30; const bottom = 22; const top = 8;
    const plotW = width - left; const plotH = height - bottom - top;
    const max = spec.max ?? niceMax(Math.max(1, ...spec.series.flatMap((s) => s.values)));
    const n = spec.labels.length;
    const band = plotW / n;
    const groupW = Math.min(band - 4, BAR_MAX * spec.series.length + GAP * (spec.series.length - 1));
    const barW = Math.max((groupW - GAP * (spec.series.length - 1)) / spec.series.length, 1);
    const svg = el("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img", "aria-label": spec.caption });
    const ticks = [...new Set([0, Number.isInteger(max / 2) ? max / 2 : null, max].filter((v) => v !== null))];
    for (const v of ticks) {
      const y = top + plotH - (v / max) * plotH;
      svg.append(el("line", { class: v ? "grid" : "axis", x1: left, x2: width, y1: y, y2: y }));
      svg.append(el("text", { class: "tick", x: left - 6, y: y + 4, "text-anchor": "end" }, format(v)));
    }
    spec.labels.forEach((label, i) => {
      const x0 = left + i * band + (band - groupW) / 2;
      const group = el("g", {});
      spec.series.forEach((s, k) => {
        const value = s.values[i];
        const hgt = (Math.min(value, max) / max) * plotH;
        const path = el("path", { class: "mark", d: column(x0 + k * (barW + GAP), top + plotH - hgt, barW, hgt) });
        path.style.fill = s.color;
        group.append(path);
      });
      const hit = el("rect", { class: "hit", x: left + i * band, y: top, width: band, height: plotH, tabindex: 0 });
      const rows = spec.series.map((s) => [s.color, s.label, format(s.values[i])]);
      const show = (e) => { group.classList.add("hovered"); showTip(e, label, rows); };
      hit.addEventListener("pointermove", show);
      hit.addEventListener("focus", () => {
        const r = hit.getBoundingClientRect();
        show({ clientX: r.left + r.width / 2, clientY: r.top });
      });
      for (const out of ["pointerleave", "blur"]) hit.addEventListener(out, () => { group.classList.remove("hovered"); hideTip(); });
      svg.append(group, hit);
      const tick = spec.tick(i);
      if (tick) svg.append(el("text", { class: "tick", x: left + i * band + band / 2, y: height - 6, "text-anchor": "middle" }, tick));
    });
    if (spec.reference) {
      const y = top + plotH - (spec.reference.value / max) * plotH;
      svg.append(el("line", { class: "ref", x1: left, x2: width, y1: y, y2: y }));
      svg.append(el("text", { class: "label", x: width, y: y - 6, "text-anchor": "end" }, spec.reference.label));
    }
    host.replaceChildren(svg);
  });
  const rows = spec.labels.map((label, i) => [label, ...spec.series.map((s) => s.values[i])]);
  const wrap = h("div", {}, host, table(spec.caption, ["", ...spec.series.map((s) => s.label)], rows));
  if (spec.series.length > 1) wrap.append(legend(spec.series));
  return wrap;
}

/** Горизонтальные полосы: имя слева, значение на конце полосы. */
export function bars({ items, caption }) {
  const row = 30;
  const host = h("div", { class: "chart" });
  responsive(host, (width) => {
    const labelW = Math.min(150, width * 0.4);
    const valueW = 32;
    const max = Math.max(1, ...items.map((i) => i.value));
    const height = items.length * row;
    const svg = el("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img", "aria-label": caption });
    items.forEach((item, i) => {
      const y = i * row;
      const w = (item.value / max) * (width - labelW - valueW - 8);
      svg.append(el("text", { class: "label", x: 0, y: y + 19 }, item.label.length > 22 ? `${item.label.slice(0, 21)}…` : item.label));
      const path = el("path", { class: "mark", d: rowBar(labelW, y + 8, Math.max(w, 2), 14) });
      path.style.fill = item.color;
      svg.append(path);
      svg.append(el("text", { class: "value", x: labelW + w + 6, y: y + 19 }, String(item.value)));
      const hit = el("rect", { class: "hit", x: 0, y, width, height: row });
      hit.addEventListener("pointermove", (e) => showTip(e, item.label, [[item.color, item.hint ?? "", String(item.value)]]));
      hit.addEventListener("pointerleave", hideTip);
      svg.append(hit);
    });
    host.replaceChildren(svg);
  });
  return h("div", {}, host, table(caption, ["", "задач"], items.map((i) => [i.label, i.value])));
}

/** Узкая полоса активности по часам: чем темнее, тем больше реальной работы. */
export function strip({ values, labels, caption }) {
  const max = Math.max(1, ...values);
  const host = h("div", { class: "chart" });
  responsive(host, (width) => {
    const cell = width / values.length;
    const svg = el("svg", { viewBox: `0 0 ${width} 22`, height: 22, role: "img", "aria-label": caption });
    values.forEach((v, i) => {
      const rect = el("rect", { x: i * cell + 1, y: 0, width: Math.max(cell - 2, 1), height: 22, rx: 3 });
      rect.style.fill = v ? "var(--s1)" : "var(--line)";
      rect.style.opacity = v ? String(0.3 + 0.7 * (v / max)) : "1";
      rect.addEventListener("pointermove", (e) => showTip(e, labels[i], [["var(--s1)", "действий", String(v)]]));
      rect.addEventListener("pointerleave", hideTip);
      svg.append(rect);
    });
    host.replaceChildren(svg);
  });
  return h("div", {}, host, table(caption, ["час", "действий"], labels.map((l, i) => [l, values[i]])));
}

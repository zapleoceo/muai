/** Графики пульта: столбцы, горизонтальные полосы и линии по времени в SVG, подсказка при наведении,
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
  tip.style.left = `${Math.max(8, Math.min(event.clientX + 14, innerWidth - box.width - 8))}px`;
  tip.style.top = `${Math.max(event.clientY - box.height - 12, 8)}px`;
}
const hideTip = () => { if (tip) tip.hidden = true; };

function dataPoint(bounds, label, rows, group) {
  const name = [label, ...rows.map(([, key, value]) => [key, value].filter(Boolean).join(" "))].join(", ");
  const hit = el("rect", { ...bounds, class: "hit", tabindex: 0, role: "img", "aria-label": name });
  const show = event => {
    group?.classList.add("hovered");
    showTip(event, label, rows);
  };
  const hide = () => { group?.classList.remove("hovered"); hideTip(); };
  hit.addEventListener("pointermove", show);
  hit.addEventListener("focus", () => {
    const r = hit.getBoundingClientRect();
    show({ clientX: r.left + r.width / 2, clientY: r.top });
  });
  hit.addEventListener("keydown", event => {
    if (event.key === "Escape" && tip && !tip.hidden) {
      event.stopPropagation();
      hide();
    }
  });
  for (const out of ["pointerleave", "blur"]) hit.addEventListener(out, hide);
  return hit;
}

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
  queueMicrotask(() => { if (host.isConnected) observer.observe(host); });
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
    const svg = el("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "group", "aria-label": spec.caption });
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
      const rows = spec.series.map((s) => [s.color, s.label, format(s.values[i])]);
      svg.append(group, dataPoint({ x: left + i * band, y: top, width: band, height: plotH }, label, rows, group));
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
  wrap.renderKey = JSON.stringify(spec);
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
    const svg = el("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "group", "aria-label": caption });
    items.forEach((item, i) => {
      const y = i * row;
      const w = (item.value / max) * (width - labelW - valueW - 8);
      svg.append(el("text", { class: "label", x: 0, y: y + 19 }, item.label.length > 22 ? `${item.label.slice(0, 21)}…` : item.label));
      const path = el("path", { class: "mark", d: rowBar(labelW, y + 8, Math.max(w, 2), 14) });
      path.style.fill = item.color;
      svg.append(path);
      svg.append(el("text", { class: "value", x: labelW + w + 6, y: y + 19 }, String(item.value)));
      const rows = [[item.color, item.hint ?? "", String(item.value)]];
      svg.append(dataPoint({ x: 0, y, width, height: row }, item.label, rows));
    });
    host.replaceChildren(svg);
  });
  const wrap = h("div", {}, host, table(caption, ["", "задач"], items.map((i) => [i.label, i.value])));
  wrap.renderKey = JSON.stringify([caption, items]);
  return wrap;
}

/** Непрерывные отрезки ряда: пропуск в данных разрывает линию, а не соединяется. */
function segments(values) {
  const out = [];
  values.forEach((v, i) => {
    if (v === null) return;
    if (i && values[i - 1] !== null) out.at(-1).push(i);
    else out.push([i]);
  });
  return out;
}

/** Маленький график без осей для строки плитки. Пропуски остаются разрывами. */
export function sparkline(series, max) {
  const svg = el("svg", { class: "sparkline", viewBox: "0 0 100 24", preserveAspectRatio: "none", "aria-hidden": "true" });
  for (const { values, color } of series) {
    for (const part of segments(values)) {
      const d = "M" + part.map((i) => `${(100 * i / (values.length - 1)).toFixed(1)},${(23 - 22 * Math.min(values[i], max) / max).toFixed(1)}`).join("L");
      const line = el("path", { d: part.length > 1 ? d : `${d}h.1`, "vector-effect": "non-scaling-stroke" });
      line.style.stroke = color;
      svg.append(line);
    }
  }
  return svg;
}

/**
 * Линии по времени. Узел постоянный: `set(spec)` перерисовывает его, не теряя фокус и открытую подсказку.
 * spec: {start, step (с), series: [{label, color, values: (number|null)[]}], max, axis: (v) => string,
 *        format: (v) => string, tick: (ms) => string, head: (ms) => string, height?}
 */
export function lines(caption) {
  const host = h("div", { class: "chart chart-lines", role: "slider", tabIndex: 0, "aria-label": caption });
  let spec = null; let width = 0; let cursor = null; let pointer = []; let marker; let x;

  function draw() {
    if (!spec || !width) return;
    const { series, max, start, step } = spec;
    const n = series[0].values.length;
    const height = spec.height ?? 120; const top = 8; const bottom = 20;
    const ticks = [max, max / 2, 0];
    const left = 8 + 6.2 * Math.max(...ticks.map((v) => spec.axis(v).length));
    const plotH = height - top - bottom;
    x = (i) => left + (i / (n - 1)) * (width - left);
    const y = (v) => top + plotH * (1 - Math.min(v, max) / max);
    const svg = el("svg", { viewBox: `0 0 ${width} ${height}`, height, "aria-hidden": "true" });
    for (const v of ticks) {
      svg.append(el("line", { class: v ? "grid" : "axis", x1: left, x2: width, y1: y(v), y2: y(v) }),
        el("text", { class: "tick", x: left - 6, y: y(v) + 4, "text-anchor": "end" }, spec.axis(v)));
    }
    const count = width < 260 ? 2 : 4;
    for (let k = 0; k <= count; k++) {
      const i = Math.round((k * (n - 1)) / count);
      svg.append(el("text", { class: "tick", x: x(i), y: height - 4,
        "text-anchor": k === 0 ? "start" : k === count ? "end" : "middle" }, spec.tick((start + i * step) * 1000)));
    }
    marker = el("line", { class: "cursor", y1: top, y2: top + plotH, visibility: "hidden" });
    svg.append(marker);
    for (const s of series) {
      for (const part of segments(s.values)) {
        const d = "M" + part.map((i) => `${x(i).toFixed(1)},${y(s.values[i]).toFixed(1)}`).join("L");
        const area = el("path", { class: "area", d: `${d}V${top + plotH}H${x(part[0]).toFixed(1)}Z` });
        const line = el("path", { class: "line", d: part.length > 1 ? d : `${d}h.1` });
        area.style.fill = line.style.stroke = s.color;
        svg.append(area, line);
      }
    }
    host.replaceChildren(svg);
    host.setAttribute("aria-valuemin", 0);
    host.setAttribute("aria-valuemax", n - 1);
    if (cursor === null) describe(n - 1);
    else show(cursor, ...pointer);
  }

  const rows = (i) => spec.series.map((s) => [s.color, s.label, s.values[i] === null ? "нет данных" : spec.format(s.values[i])]);
  const head = (i) => spec.head((spec.start + i * spec.step) * 1000);
  function describe(i) {
    host.setAttribute("aria-valuenow", i);
    host.setAttribute("aria-valuetext", [head(i), ...rows(i).map(([, label, value]) => `${label} ${value}`)].join(", "));
  }
  function show(i, clientX, clientY) {
    pointer = [clientX, clientY];
    cursor = Math.max(0, Math.min(spec.series[0].values.length - 1, i));
    marker.setAttribute("x1", x(cursor));
    marker.setAttribute("x2", x(cursor));
    marker.setAttribute("visibility", "visible");
    describe(cursor);
    const box = host.getBoundingClientRect();
    showTip({ clientX: clientX ?? box.left + x(cursor), clientY: clientY ?? box.top }, head(cursor), rows(cursor));
  }
  function hide() {
    cursor = null;
    marker?.setAttribute("visibility", "hidden");
    hideTip();
  }
  const pointed = (event) => {
    if (!marker) return;
    const at = event.clientX - host.getBoundingClientRect().left;
    show(Math.round((at - x(0)) / (x(1) - x(0))), event.clientX, event.clientY);
  };
  host.addEventListener("pointermove", pointed);
  host.addEventListener("pointerdown", pointed);
  for (const out of ["pointerleave", "pointercancel", "blur"]) host.addEventListener(out, hide);
  host.addEventListener("focus", () => { if (marker && cursor === null) show(Infinity); });
  host.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && cursor !== null) {
      event.stopPropagation();
      return hide();
    }
    const at = cursor ?? spec?.series[0].values.length;
    const next = { ArrowRight: at + 1, ArrowUp: at + 1, ArrowLeft: at - 1, ArrowDown: at - 1, Home: 0, End: Infinity }[event.key];
    if (next === undefined || !marker) return;
    event.preventDefault();
    show(next);
  });
  responsive(host, (w) => { width = w; draw(); });
  return { root: host, set: (next) => { spec = next; draw(); } };
}

/** Граф людей: раскладка по силам и рисунок в SVG. Узлы — кнопки, пользоваться можно с клавиатуры. */
import { svg } from "../../studio/ui.js";

const W = 900;
const H = 600;
const STEPS = 160;

/** Начальное кольцо и силы: отталкивание всех от всех, притяжение по связям, тяга к центру. */
export function layout(nodes, edges) {
  const index = new Map(nodes.map((n, i) => [n.id, i]));
  const pts = nodes.map((_, i) => ({
    x: W / 2 + Math.cos((2 * Math.PI * i) / nodes.length) * W / 3,
    y: H / 2 + Math.sin((2 * Math.PI * i) / nodes.length) * H / 3, dx: 0, dy: 0 }));
  const links = edges.map((e) => [index.get(e.source), index.get(e.target)]).filter(([a, b]) => a !== undefined && b !== undefined);
  for (let step = 0; step < STEPS; step++) {
    const cool = 1 - step / STEPS;
    for (const p of pts) { p.dx = (W / 2 - p.x) * 0.01; p.dy = (H / 2 - p.y) * 0.01; }
    for (let i = 0; i < pts.length; i++) {
      for (let j = i + 1; j < pts.length; j++) {
        const a = pts[i];
        const b = pts[j];
        const dx = a.x - b.x || 0.1;
        const dy = a.y - b.y || 0.1;
        const d2 = Math.max(dx * dx + dy * dy, 25);
        const f = 1800 / d2;
        a.dx += dx * f; a.dy += dy * f; b.dx -= dx * f; b.dy -= dy * f;
      }
    }
    for (const [i, j] of links) {
      const a = pts[i];
      const b = pts[j];
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const pull = (Math.hypot(dx, dy) - 70) * 0.02;
      a.dx += dx * pull; a.dy += dy * pull; b.dx -= dx * pull; b.dy -= dy * pull;
    }
    for (const p of pts) {
      p.x = Math.min(W - 20, Math.max(20, p.x + Math.max(-30, Math.min(30, p.dx)) * cool));
      p.y = Math.min(H - 20, Math.max(20, p.y + Math.max(-30, Math.min(30, p.dy)) * cool));
    }
  }
  return pts;
}

const hue = (cluster) => (cluster === null || cluster === undefined ? "var(--text-3)" : `hsl(${(cluster * 47) % 360} 55% 55%)`);

/** @param {{nodes: any[], edges: any[], focus_id?: number|null}} data @param {(id: number) => void} pick */
export function drawGraph(data, pick, selected) {
  const pts = layout(data.nodes, data.edges);
  const where = new Map(data.nodes.map((n, i) => [n.id, pts[i]]));
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "vera-graph", role: "group", "aria-label": "Граф людей" });
  for (const e of data.edges) {
    const a = where.get(e.source);
    const b = where.get(e.target);
    if (a && b) root.append(svg("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, stroke: "var(--line-strong)", "stroke-width": 1 }));
  }
  data.nodes.forEach((n, i) => {
    const r = 5 + Math.min(10, Math.sqrt(n.degree || 1) * 2);
    const label = svg("text", { x: pts[i].x + r + 3, y: pts[i].y + 4, "font-size": 11, fill: "currentColor" }, n.name);
    const dot = svg("circle", { r, fill: hue(n.cluster), stroke: n.id === selected || n.id === data.focus_id ? "var(--accent)" : "none",
      "stroke-width": 3 });
    const node = svg("g", { tabindex: 0, role: "button", "aria-label": n.name });
    dot.setAttribute("cx", pts[i].x);
    dot.setAttribute("cy", pts[i].y);
    node.append(dot, label);
    node.addEventListener("click", () => pick(n.id));
    node.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); pick(n.id); } });
    root.append(node);
  });
  return root;
}
